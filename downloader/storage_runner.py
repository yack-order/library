"""Opaque-ID job runner for inventory, sanitizing imports and cold-to-hot transfers."""
import json
import os
from pathlib import Path
import re
import tempfile
import subprocess
import sys
import time
import threading
from typing import NamedTuple
import uuid

from runner import ArchiveError, Client, digest, upload, verify_upload, report_unexpected_failure
from drive_storage import Drive
from archive_inspector import inspect_archive
from gofile_presence import check_page


class StorageClient(Client):
    def __init__(self):
        super().__init__()
        self.base=self.base.replace('/archive/jobs/','/archive/drive/jobs/')
        batch=os.environ.get('TOYO_ARCHIVE_BATCH')
        if batch:self.headers['X-Archive-Batch']=batch


def inventory(client,source):
    client.stage='inventory'
    drive=Drive(source['readToken'],refresh=lambda:client.call('source')['readToken'])
    cursor=source['checkpoint'].get('cursor') or {'queue':[source['sourceFolder']],'parent':None,'page':None,'seen':[]}
    while cursor['queue'] or cursor['parent']:
        if not cursor['parent']:
            cursor['parent']=cursor['queue'].pop(0);cursor['page']=None
        parent=cursor['parent']
        response=drive.json('files',q="'%s' in parents and trashed=false" % parent,
                            pageSize=25,pageToken=cursor['page'] or '',supportsAllDrives='true',includeItemsFromAllDrives='true',
                            fields='nextPageToken,files(id,name,mimeType,size,version,parents,capabilities(canDownload))')
        files=[]
        for item in response.get('files',[]):
            if parent not in item.get('parents',[]):raise ArchiveError('source_changed')
            if item.get('mimeType')=='application/vnd.google-apps.folder':
                if item['id'] not in cursor['seen']:
                    cursor['queue'].append(item['id']);cursor['seen'].append(item['id'])
                    if len(cursor['seen'])>1000:raise ArchiveError('resource_limit')
            elif item.get('name','').lower().endswith('.7z'):
                size=int(item.get('size',0))
                if 0<size<=20*1024**3:
                    files.append({'id':item['id'],'version':str(item.get('version','')),'parent':parent,'name':item['name'],'bytes':size})
        cursor['page']=response.get('nextPageToken')
        if not cursor['page']:cursor['parent']=None
        client.call('inventory-page',{'files':files,'cursor':cursor})
        if client.lost.is_set():raise ArchiveError('source_unavailable')
    client.call('complete',{})


def seed(client,source,work):
    client.stage='fetching'
    checkpoint=source['checkpoint']
    if checkpoint.get('coldReceipt'):
        client.call('complete',{});return
    write=Drive(source['writeToken'],lambda value:client.call('checkpoint',value),refresh=lambda:client.call('source')['writeToken'])
    if source['kind']=='import':
        receipt=source.get('reusableReceipt')
        if not receipt:raise ArchiveError('verification_unavailable')
        client.stage='verifying'
        # No original download, sanitization, compression or upload during import.
        metadata=write.metadata(receipt['driveFileId'])
        if source['destinationFolder'] not in metadata.get('parents',[]):raise ArchiveError('verification_failed')
        verified=write.readback(metadata,work,receipt['cardId'],receipt['variant'],receipt['index'],receipt['sha256'])
        for key in ['driveFileId','cardId','variant','filename','bytes','sha256','md5','index']:
            if verified[key]!=receipt[key]:raise ArchiveError('verification_failed')
        client.call('cold-receipt',verified);client.call('complete',{});return
    if checkpoint.get('inspectionArtifact'):
        # Publication succeeded before interruption; complete without repacking.
        client.call('complete',{});return
    candidate=source['candidate']
    read=Drive(source['readToken'],refresh=lambda:client.call('source')['readToken'])
    metadata=read.metadata(candidate['source_file'])
    if candidate['source_parent'] not in metadata.get('parents',[]):raise ArchiveError('source_changed')
    original=work/candidate['filename']
    if original.name!=candidate['filename'] or '/' in candidate['filename'] or '\\' in candidate['filename']:
        raise ArchiveError('unsafe_archive')
    read.download(candidate['source_file'],original,expected_version=candidate['source_version'])
    client.stage='inspecting'
    retained_upload=any(checkpoint.get(key) for key in ['uploadSha256','uploadSession','uploadedFile'])
    result=inspect_archive(original,work,fast_large=not retained_upload)
    if result.get('rawMetadata') and not checkpoint.get('stagedMetadata'):
        # Preserve exact JSON privately now; normal ingestion waits for import.
        import requests
        raw=Path(result['rawMetadata']).read_bytes()
        response=requests.post(client.base+'/metadata',data=raw,headers={**client.headers,'Content-Type':'application/json'},timeout=(10,120),allow_redirects=False)
        try:
            if response.status_code!=200:raise ArchiveError('identity_conflict')
        finally:response.close()
    client.stage='uploading'
    folder=source['destinationFolder']
    if source.get('organizedStorage'):
        folder=client.call('storage-folder',{'cardId':result['cardId']})['folder']
    receipt=write.upload(result['path'],folder,os.environ['TOYO_ARCHIVE_JOB'],result['cardId'],result['variant'],result['index'],checkpoint)
    inspection={key:result[key] for key in ['cardId','variant','sha256','bytes','title','tracks','sourceSha256']}
    client.call('inspection',{**inspection,'formatVersion':1,'receipt':receipt});client.call('complete',{})


class DeliveryResult(NamedTuple):
    presence: str | None
    check_only: bool = False
    resumed_receipt: bool = False
    restored: bool = False


def deliver(client,source,work):
    client.stage='checking'
    checkpoint=source['checkpoint'];object=source['object']
    if source.get('checkOnly'):
        presence=check_page(source['hot']['pageUrl'],object['filename']) if source.get('hot') else 'missing'
        client.call('page-result',{'presence':presence})
        if presence=='unknown':raise ArchiveError('page_unknown')
        client.call('complete',{'presence':presence})
        return DeliveryResult(presence if source.get('hot') else None, check_only=True)
    if checkpoint.get('hotReceipt'):
        receipt=verify_upload(checkpoint['hotReceipt'])
        if receipt['verification']=='provider-metadata':
            presence=check_page(receipt['pageUrl'],object['filename'])
            client.call('page-result',{'presence':presence})
            if presence!='present':raise ArchiveError('page_unknown' if presence=='unknown' else 'verification_failed')
            client.call('complete',{'presence':'present'})
            return DeliveryResult('present', resumed_receipt=True)
        client.call('complete',{'presence':'missing'})
        return DeliveryResult(None, resumed_receipt=True)
    if checkpoint.get('uploadStarted'):raise ArchiveError('upload_uncertain')
    presence=check_page(source['hot']['pageUrl'],object['filename']) if source.get('hot') else 'missing'
    client.call('page-result',{'presence':presence})
    # New servers explicitly permit cold restoration after an inconclusive hot
    # check. Preserve the observed result; older servers retain their policy.
    if presence=='unknown' and not source.get('restoreUnknown'):raise ArchiveError('page_unknown')
    if presence=='present':
        client.call('complete',{'presence':'present'})
        return DeliveryResult('present')
    client.stage='restoring'
    drive=Drive(source['runtimeToken'],refresh=lambda:client.call('source')['runtimeToken']);path=work/object['filename']
    if path.name!=object['filename']:raise ArchiveError('unsafe_archive')
    metadata=drive.download(object['drive_file_id'],path,maximum=object['bytes'],expected_version=object['drive_version'],allow_trashed=source.get('preservation',False),expected_sha256=object['sha256'])
    if source['destinationFolder'] not in metadata.get('parents',[]) or digest(path)!=object['sha256']:
        raise ArchiveError('verification_failed')
    client.call('upload-intent',{});client.stage='uploading'
    upload(path,source['gofileToken'],on_uploaded=lambda receipt:client.call('hot-receipt',receipt))
    client.call('complete',{'presence':'missing'})
    return DeliveryResult(presence if source.get('hot') else None, restored=True)


def handover(client,source,work):
    client.stage='handover'
    drive=Drive(source['runtimeToken'],lambda value:client.call('checkpoint',value),refresh=lambda:client.call('source')['runtimeToken'])
    if not source['checkpoint'].get('writeProbeVerified'):
        import py7zr
        probe=work/('toyo-handover-'+os.environ['TOYO_ARCHIVE_JOB']+'.7z')
        text=work/'probe.txt';text.write_text('Toyo private archive write/readback probe\n')
        with py7zr.SevenZipFile(probe,'w') as archive:archive.write(text,'probe.txt')
        receipt=drive.upload(probe,source['destinationFolder'],os.environ['TOYO_ARCHIVE_JOB'],'probe','full',{'title':'Private write/readback probe','tracks':1},source['checkpoint'])
        client.call('write-probe',receipt)
    while True:
        client.stage='verifying'
        objects=source.get('objects',[])
        if not objects:break
        checked=[]
        for object in objects:
            current=drive.metadata(object['drive_file_id']);version=str(current['version'])
            changed=version!=object['drive_version']
            metadata=drive.download(object['drive_file_id'],work/'read-probe',maximum=object['bytes'],expected_version=version,probe=not changed)
            if object.get('drive_folder',source['destinationFolder']) not in metadata.get('parents',[]):raise ArchiveError('verification_failed')
            item={'id':object['id'],'driveVersion':version}
            if changed:
                checksum=digest(work/'read-probe')
                if checksum!=object['sha256']:raise ArchiveError('verification_failed')
                item['verifiedSha256']=checksum
            checked.append(item)
        client.call('handover-page',{'objects':checked});source=client.call('source')
        if client.lost.is_set():raise ArchiveError('source_unavailable')
    client.call('complete',{})


def backfill_interactive(client, source, work):
    from interactive_backfill import run_repack

    obj = source['object']
    checkpoint = source['checkpoint']
    folder = source['folder']
    drive = Drive(
        source['runtimeToken'], lambda value: client.call('checkpoint', value),
        refresh=lambda: client.call('source')['runtimeToken'],
    )
    filename = obj['filename']
    if Path(filename).name != filename or '\\' in filename or not filename.lower().endswith('.7z'):
        raise ArchiveError('unsafe_archive')
    original = work / filename
    metadata = drive.download(
        obj['drive_file_id'], original, maximum=obj['bytes'],
        expected_version=obj['drive_version'], expected_sha256=obj['sha256'],
    )
    if folder not in metadata.get('parents', []) or digest(original) != obj['sha256']:
        raise ArchiveError('verification_failed')
    client.stage = 'inspecting'
    mode = source['mode']
    finding = run_repack(original, work / 'first', obj['card_id'], mode, source.get('snapshot'))
    snapshot_sha = finding.pop('snapshotSha', None)
    if snapshot_sha:
        snapshot = client.call('interactive-snapshot', {'sha': snapshot_sha}).get('snapshot')
        if snapshot:
            finding = run_repack(original, work / 'pinned', obj['card_id'], mode, snapshot)
            finding.pop('snapshotSha', None)
    archive = finding.pop('archive', None)
    if mode == 'inspect':
        client.call('interactive-result', {'finding': finding})
        return
    if not archive:
        raise ArchiveError('verification_failed')
    new_file = Path(archive).with_name(filename)
    if Path(archive) != new_file:
        Path(archive).rename(new_file)
    index = json.loads(obj['index_json'])
    index['tracks'] = finding['tracks']
    client.stage = 'uploading'
    receipt = drive.upload(new_file, folder, os.environ['TOYO_ARCHIVE_JOB'], obj['card_id'], obj['variant'], index, checkpoint)
    client.call('interactive-result', {'finding': finding, 'receipt': receipt})


def _log_success(kind, delivery, started):
    # Only fixed labels and local outcomes. Never serialize a source or receipt.
    if kind == 'delivery':
        presence = delivery.presence
        event = {
            'event': 'archive.delivery_completed',
            'presence': presence if presence in ('present', 'missing', 'unknown') else None,
            'check_only': delivery.check_only,
            'resumed_receipt': delivery.resumed_receipt,
            # A successful fresh restore always includes a verified upload.
            'restored': delivery.restored,
        }
    elif kind in ('inventory', 'inspect', 'import', 'interactive-backfill', 'handover'):
        event = {'event': 'archive.storage_completed', 'kind': kind}
    else:
        return
    event['wall_seconds'] = round(time.monotonic() - started, 3)
    print(json.dumps(event), flush=True)


def run_one():
    client=None
    started = time.monotonic()
    delivery = None
    try:
        client=StorageClient();claimed=client.call('claim');client.headers['X-Archive-Lease']=claimed['leaseToken']
        heartbeat=threading.Thread(target=client.heartbeats,daemon=True);heartbeat.start()
        with tempfile.TemporaryDirectory(prefix='toyo-storage-') as directory:
            source=client.call('source');work=Path(directory)
            if source['kind']=='inventory':inventory(client,source)
            elif source['kind'] in ('inspect','import'):seed(client,source,work)
            elif source['kind']=='interactive-backfill':backfill_interactive(client,source,work)
            elif source['kind']=='delivery':delivery=deliver(client,source,work)
            elif source['kind']=='handover':handover(client,source,work)
            else:raise ArchiveError('processing_failed')
    except Exception as error:
        code=error.code if isinstance(error,ArchiveError) else 'processing_failed'
        if not isinstance(error,ArchiveError):report_unexpected_failure(error,client.stage if client else 'other')
        if client and 'X-Archive-Lease' in client.headers:
            try:client.call('fail',{'code':code})
            except Exception:pass
        print('Storage job failed: '+code);return 1
    else:
        # The server has accepted the job. A logging error must not escape.
        try:
            print('Storage job completed')
            _log_success(source['kind'], delivery, started)
        except Exception:
            pass
        return 0
    finally:
        if client:client.stopped.set()


def main():
    # Fresh subprocesses isolate redaction state, credentials, heartbeats and temp
    # files per archive while reusing the runner's installed dependencies.
    try:
        raw=os.environ.get('TOYO_ARCHIVE_JOBS','')
        jobs=json.loads(raw) if raw else [os.environ.get('TOYO_ARCHIVE_JOB','')]
        if (not isinstance(jobs,list) or not 1<=len(jobs)<=10 or
                any(not isinstance(job,str) or str(uuid.UUID(job))!=job for job in jobs) or
                len(set(jobs))!=len(jobs)):
            raise ValueError()
        batch=os.environ.get('TOYO_ARCHIVE_BATCH','')
        if batch and str(uuid.UUID(batch))!=batch:raise ValueError()
    except (ValueError,TypeError,AttributeError):
        print('Storage batch failed: configuration_failed');return 1
    deadline=time.monotonic()+300*60
    failed=0
    for number,job in enumerate(jobs,1):
        remaining=deadline-time.monotonic()
        if remaining<=0:
            print('Storage batch paused: runtime_limit');return 1
        env={**os.environ,'TOYO_ARCHIVE_JOB':job}
        try:
            result=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--single'],env=env,timeout=remaining)
            failed+=int(result.returncode!=0)
        except subprocess.TimeoutExpired:
            print('Storage batch paused: runtime_limit');return 1
        # Controlled counts only; file names and private inputs never enter logs.
        print(f'Storage batch progress: {number}/{len(jobs)}; failed={failed}',flush=True)
    return int(failed>0)


if __name__=='__main__':raise SystemExit(run_one() if sys.argv[1:]==['--single'] else main())
