"""Bounded Drive transfers. OAuth refresh tokens remain in Toyo, never this runner."""
import hashlib
import json
from pathlib import Path
import re
import time
import tempfile
from urllib.parse import urlencode, urljoin, urlsplit

import requests
from runner import ArchiveError, digest, public_url

MAX_ARCHIVE = 20 * 1024**3
CHUNK = 8 * 1024**2  # A multiple of Google's 256 KiB resumable chunk unit.


def _file_checksums(path, *, sha256, md5):
    hashes = {}
    if sha256:
        hashes['sha256'] = hashlib.sha256()
    if md5:
        hashes['md5'] = hashlib.md5()
    if hashes:
        with open(path, 'rb') as handle:
            for chunk in iter(lambda: handle.read(1024**2), b''):
                for hasher in hashes.values():
                    hasher.update(chunk)
    return {algorithm: hasher.hexdigest() for algorithm, hasher in hashes.items()}


class Drive:
    def __init__(self, token, checkpoint=None, refresh=None):
        if not token:
            raise ArchiveError('reconnect_required')
        self.token = token
        self.checkpoint = checkpoint or (lambda data: None)
        self.refresh=refresh

    def request(self, method, url, *, transport=None, **kwargs):
        headers=dict(kwargs.pop('headers',{}))
        parsed=urlsplit(url)
        operation=('upload_status' if headers.get('Content-Length')=='0' else 'upload_chunk') if method=='put' else 'upload_start' if method=='post' else 'download' if 'alt=media' in parsed.query else 'lookup' if parsed.path.rstrip('/')=='/drive/v3/files' else 'metadata'
        send = getattr(requests if transport is None else transport, method)
        for attempt in range(2):
            headers['Authorization']='Bearer '+self.token
            if transport is not None:
                # Reuse the connection without carrying cookies across requests.
                transport.cookies.clear()
            try:
                response = send(url, headers=headers, **kwargs)
            except requests.exceptions.RequestException as error:
                kind='timeout' if isinstance(error,requests.exceptions.Timeout) else 'connection' if isinstance(error,requests.exceptions.ConnectionError) else 'request'
                print(json.dumps({'event':'archive.drive_failure','operation':operation,'kind':kind}))
                raise
            if response.status_code>=400:
                reason='other'
                # Read only a bounded error body and emit a fixed provider code.
                # Never log URLs, headers, tokens, exception text or message fields.
                try:
                    raw=bytearray()
                    for chunk in response.iter_content(4096):
                        raw.extend(chunk)
                        if len(raw)>16384:break
                    if len(raw)<=16384:
                        allowed={'storageQuotaExceeded','userRateLimitExceeded','rateLimitExceeded','dailyLimitExceeded','downloadQuotaExceeded','authError','notFound','insufficientFilePermissions','backendError'}
                        observed={e.get('reason') for e in json.loads(raw).get('error',{}).get('errors',[])}
                        reason=next(iter(sorted(observed&allowed)),'other')
                except Exception:pass
                print(json.dumps({'event':'archive.drive_failure','operation':operation,'http_status':response.status_code,'reason':reason}))
            if response.status_code!=401 or not self.refresh or attempt:return response
            response.close();self.token=self.refresh()
        raise ArchiveError('reconnect_required')

    def json(self, path, **params):
        url = 'https://www.googleapis.com/drive/v3/' + path
        if params:
            url += '?' + urlencode(params)
        try:
            with self.request('get',url,stream=True,timeout=(10, 30),allow_redirects=False) as response:
                if response.status_code != 200 or int(response.headers.get('Content-Length', 0)) > 2*1024**2:
                    raise ArchiveError('drive_failed')
                chunks=[];size=0
                for chunk in response.iter_content(65536):
                    size+=len(chunk)
                    if size>2*1024**2:raise ArchiveError('resource_limit')
                    chunks.append(chunk)
                return json.loads(b''.join(chunks))
        except ArchiveError:
            raise
        except Exception:
            raise ArchiveError('drive_failed') from None

    def metadata(self, file_id):
        if not re.fullmatch(r'[A-Za-z0-9_-]{10,200}', file_id):
            raise ArchiveError('drive_failed')
        return self.json('files/'+file_id, supportsAllDrives='true',
                         fields='id,name,parents,version,size,md5Checksum,sha256Checksum,trashed,capabilities(canDownload),appProperties')

    def download(self, file_id, path, *, maximum=MAX_ARCHIVE, expected_version=None, probe=False, allow_trashed=False, expected_sha256=None):
        metadata, _ = self._download(file_id, path, maximum=maximum, expected_version=expected_version,
                                     probe=probe, allow_trashed=allow_trashed, expected_sha256=expected_sha256)
        return metadata

    def _download(self, file_id, path, *, maximum=MAX_ARCHIVE, expected_version=None, probe=False,
                  allow_trashed=False, expected_sha256=None, receipt_checksums=False):
        metadata = self.metadata(file_id)
        if (metadata.get('trashed') and not allow_trashed) or not metadata.get('capabilities', {}).get('canDownload'):
            raise ArchiveError('source_unavailable')
        if expected_version and str(metadata.get('version')) != str(expected_version):
            # Drive revisions include metadata changes. Only the original SHA-256
            # permits drift; a range probe cannot verify the complete bytes.
            if probe or not expected_sha256 or metadata.get('sha256Checksum') != expected_sha256:
                raise ArchiveError('source_changed')
        if int(metadata.get('size', 0)) > maximum:
            raise ArchiveError('resource_limit')
        url = 'https://www.googleapis.com/drive/v3/files/'+file_id+'?alt=media&supportsAllDrives=true'
        try:
            started = time.monotonic()
            for redirect in range(4):
                host = urlsplit(public_url(url)).hostname
                if host != 'www.googleapis.com' and not host.endswith('.googleusercontent.com'):
                    raise ArchiveError('drive_failed')
                headers = {'Accept-Encoding': 'identity'}
                if host == 'www.googleapis.com':
                    headers['Authorization'] = 'Bearer '+self.token
                if probe:
                    headers['Range'] = 'bytes=0-0'
                request=self.request('get',url,headers=headers,stream=True,timeout=(10,30),allow_redirects=False) if host=='www.googleapis.com' else requests.get(url,headers=headers,stream=True,timeout=(10,30),allow_redirects=False)
                with request as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers['Location']); continue
                    if response.status_code not in (200, 206) or ('text/html' in response.headers.get('Content-Type','')):
                        raise ArchiveError('drive_failed')
                    size = 0
                    with open(path, 'wb') as handle:
                        for chunk in response.iter_content(65536):
                            if probe:
                                if chunk:
                                    handle.write(chunk[:1])
                                    return metadata, {}
                            size += len(chunk)
                            if size > maximum or time.monotonic()-started > 1200:
                                raise ArchiveError('resource_limit')
                            handle.write(chunk)
                    if not size or size != int(metadata['size']):
                        raise ArchiveError('verification_failed')
                    provider_md5 = metadata.get('md5Checksum')
                    checksums = _file_checksums(path, sha256=receipt_checksums or expected_sha256,
                                                md5=receipt_checksums or provider_md5)
                    if provider_md5 and checksums['md5'] != provider_md5:
                        raise ArchiveError('verification_failed')
                    if expected_sha256 and checksums['sha256'] != expected_sha256:
                        raise ArchiveError('verification_failed')
                    return metadata, checksums
            raise ArchiveError('drive_failed')
        except ArchiveError:
            Path(path).unlink(missing_ok=True); raise
        except Exception:
            Path(path).unlink(missing_ok=True)
            raise ArchiveError('drive_failed') from None

    @staticmethod
    def session_url(url):
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or parsed.hostname != 'www.googleapis.com' or parsed.username or parsed.password or parsed.port not in (None,443):
            raise ArchiveError('drive_failed')
        if not parsed.path.startswith('/upload/drive/'):
            raise ArchiveError('drive_failed')
        return url

    def upload(self, path, folder, job_id, card_id, variant, index, resume=None):
        path=Path(path); sha=digest(path); size=path.stat().st_size
        if not 0 < size <= MAX_ARCHIVE: raise ArchiveError('resource_limit')
        resume=resume or {}
        # Recheck policy immediately before any Drive lookup/session/write.
        self.checkpoint({'uploadCardId':card_id,'uploadSha256':sha,'uploadBytes':size,'uploadFolder':folder})
        print(json.dumps({'event':'archive.drive_upload','bytes':size,'saved_session':bool(resume.get('uploadSession')),'same_checkpoint_checksum':resume.get('uploadSha256')==sha}))
        # Locate an acknowledged write after interruption without repeating it.
        if resume.get('uploadedFile'):
            matches=[self.metadata(resume['uploadedFile'])]
        else:
            query="'%s' in parents and trashed=false and (appProperties has { key='toyoJob' and value='%s' } or appProperties has { key='toyoSha256' and value='%s' })" % (folder,job_id,sha)
            matches=self.json('files',q=query,pageSize=10,fields='files(id,name,parents,version,size,md5Checksum,sha256Checksum,appProperties)',supportsAllDrives='true',includeItemsFromAllDrives='true').get('files',[])
        if matches:
            file=matches[0]
            properties=file.get('appProperties',{})
            if folder not in file.get('parents',[]) or (properties.get('toyoJob')!=job_id and properties.get('toyoSha256')!=sha):
                raise ArchiveError('verification_failed')
            expected_sha=file['appProperties'].get('toyoSha256')
            self.checkpoint({'uploadedFile':file['id'],'uploadCardId':card_id,'uploadSha256':expected_sha,'uploadBytes':size,'uploadFolder':folder})
            return self.readback(file, path.parent, card_id, variant, index, expected_sha)
        with requests.Session() as transport:
            transport.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
            headers={'Authorization':'Bearer '+self.token}
            session=resume.get('uploadSession') if resume.get('uploadSha256')==sha else None
            saved_session=bool(session)
            offset=0
            for probe in range(2):
                if not session:session=self.start_upload(path,folder,job_id,sha,size)
                session=self.session_url(session)
                with self.request('put',session,transport=transport,headers={**headers,'Content-Length':'0','Content-Range':'bytes */'+str(size)},data=b'',timeout=(10,30),allow_redirects=False) as response:
                    if response.status_code in (200,201):
                        file_id=response.json()['id'];self.checkpoint({'uploadedFile':file_id,'uploadCardId':card_id,'uploadSha256':sha,'uploadBytes':size,'uploadFolder':folder})
                        return self.readback(self.metadata(file_id),path.parent,card_id,variant,index,sha)
                    if response.status_code==404 and saved_session and probe==0:
                        # Google expires resumable sessions. Recheck the exact original
                        # write before replacing one; unknown/ambiguous outcomes stop.
                        query="'%s' in parents and trashed=false and appProperties has { key='toyoJob' and value='%s' } and appProperties has { key='toyoSha256' and value='%s' }" % (folder,job_id,sha)
                        found=self.json('files',q=query,pageSize=2,fields='files(id),nextPageToken',supportsAllDrives='true',includeItemsFromAllDrives='true')
                        files=found.get('files',[])
                        if len(files)>1 or found.get('nextPageToken'):raise ArchiveError('verification_failed')
                        if files:
                            file=self.metadata(files[0]['id']);properties=file.get('appProperties',{})
                            if (folder not in file.get('parents',[]) or properties.get('toyoJob')!=job_id
                                    or properties.get('toyoSha256')!=sha or int(file.get('size',0))!=size
                                    or file.get('trashed') or file.get('capabilities',{}).get('canDownload') is not True):
                                raise ArchiveError('verification_failed')
                            self.checkpoint({'uploadedFile':file['id'],'uploadCardId':card_id,'uploadSha256':sha,'uploadBytes':size,'uploadFolder':folder})
                            return self.readback(file,path.parent,card_id,variant,index,sha)
                        print(json.dumps({'event':'archive.drive_session_expired','completed_matches':0,'replacement_limit':1}))
                        session=None
                        continue
                    if response.status_code != 308:raise ArchiveError('drive_failed')
                    if response.headers.get('Range'):offset=int(response.headers['Range'].rsplit('-',1)[1])+1
                    break
            else:raise ArchiveError('drive_failed')
            with open(path,'rb') as handle:
                handle.seek(offset)
                while offset<size:
                    chunk=handle.read(min(CHUNK,size-offset))
                    if not chunk:raise ArchiveError('verification_failed')
                    end=offset+len(chunk)-1
                    with self.request('put',session,transport=transport,headers={**headers,'Content-Type':'application/x-7z-compressed','Content-Length':str(len(chunk)),'Content-Range':f'bytes {offset}-{end}/{size}'},
                                      data=chunk,timeout=(10,120),allow_redirects=False) as response:
                        if response.status_code in (200,201):
                            file_id=response.json()['id'];self.checkpoint({'uploadedFile':file_id,'uploadCardId':card_id,'uploadSha256':sha,'uploadBytes':size,'uploadFolder':folder})
                            return self.readback(self.metadata(file_id),path.parent,card_id,variant,index,sha)
                        if response.status_code!=308:raise ArchiveError('drive_failed')
                        acknowledged=int(response.headers.get('Range','bytes=0-'+str(end)).rsplit('-',1)[1])+1
                        if acknowledged!=end+1:raise ArchiveError('drive_failed')
                        offset=acknowledged
            raise ArchiveError('drive_failed')

    def start_upload(self,path,folder,job_id,sha,size):
        quota=self.json('about',fields='storageQuota').get('storageQuota',{})
        if quota.get('limit') and int(quota['limit'])-int(quota.get('usage',0))<size:
            raise ArchiveError('provider_quota_exceeded')
        metadata={'name':path.name,'parents':[folder],'appProperties':{'toyoJob':job_id,'toyoSha256':sha}}
        with self.request('post','https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true',
                          headers={'Content-Type':'application/json','X-Upload-Content-Type':'application/x-7z-compressed','X-Upload-Content-Length':str(size)},
                          json=metadata,timeout=(10,30),allow_redirects=False) as response:
            if response.status_code not in (200,201) or 'Location' not in response.headers:raise ArchiveError('drive_failed')
            session=self.session_url(response.headers['Location'])
        self.checkpoint({'uploadSession':session,'uploadSha256':sha,'uploadBytes':size})
        return session

    def recover_uploaded(self, work, folder, job_id, card_id, progress):
        """Finish an acknowledged runner upload without fetching media or writing Drive."""
        try:
            return self._recover_uploaded(work,folder,job_id,card_id,progress)
        except ArchiveError:
            raise
        except (ValueError,KeyError,TypeError,AttributeError,OSError):
            raise ArchiveError('verification_failed') from None

    def _recover_uploaded(self, work, folder, job_id, card_id, progress):
        from archive_inspector import verify_generated_archive
        if not re.fullmatch(r'(?:[A-Za-z0-9]{5}|sooperbooks:[A-Za-z0-9_-]{1,184})',str(card_id)) or not isinstance(progress,dict):
            raise ArchiveError('verification_failed')
        sha=progress.get('uploadSha256')
        if not isinstance(sha,str) or not re.fullmatch(r'[a-f0-9]{64}',sha):
            raise ArchiveError('verification_unavailable')
        if progress.get('uploadedFile'):
            file=self.metadata(progress['uploadedFile'])
        else:
            # An upload can finish before its final acknowledgement is saved.
            # Locate only an unambiguous completed original write; never start one.
            if not progress.get('uploadSession'):
                raise ArchiveError('verification_unavailable')
            self.session_url(progress['uploadSession'])
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}',str(folder)) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(job_id)):
                raise ArchiveError('verification_failed')
            query="'%s' in parents and trashed=false and appProperties has { key='toyoJob' and value='%s' } and appProperties has { key='toyoSha256' and value='%s' }" % (folder,job_id,sha)
            found=self.json('files',q=query,pageSize=2,fields='files(id),nextPageToken',supportsAllDrives='true',includeItemsFromAllDrives='true')
            files=found.get('files',[])
            print(json.dumps({'event':'archive.retained_upload','completed_matches':len(files),'additional_matches':bool(found.get('nextPageToken'))}))
            if not files:raise ArchiveError('verification_unavailable')
            if len(files)!=1 or found.get('nextPageToken'):raise ArchiveError('verification_failed')
            file=self.metadata(files[0]['id'])
        properties=file.get('appProperties',{})
        filename=file.get('name','')
        if (file.get('trashed') or file.get('capabilities',{}).get('canDownload') is not True
                or folder not in file.get('parents',[]) or properties.get('toyoJob')!=job_id
                or properties.get('toyoSha256')!=sha or not isinstance(filename,str)
                or len(filename)>240 or re.search(r'[/\\\x00-\x1f]',filename)
                or not re.search(r'\['+re.escape(card_id.removeprefix('sooperbooks:'))+r'\] \(\d{4}-\d{2}-\d{2}\)\.7z$',filename)):
            raise ArchiveError('verification_failed')
        with tempfile.TemporaryDirectory(prefix='retained-upload-',dir=work) as temporary:
            archive=Path(temporary)/'retained.7z'
            latest, checksums = self._download(file['id'], archive, expected_version=str(file['version']),
                                               expected_sha256=sha, receipt_checksums=True)
            size = archive.stat().st_size
            if size != int(file.get('size', 0)):
                raise ArchiveError('verification_failed')
            expanded=Path(temporary)/'verified';expanded.mkdir()
            verify_generated_archive(archive,expanded)
            root=next(expanded.iterdir())
            manifest=json.loads((root/'manifest.json').read_text())
            candidates=[p for p in root.glob('*.json') if p.name not in {'manifest.json','source-snapshot.json'}]
            if len(candidates)!=1 or candidates[0].stat().st_size>4*1024**2:
                raise ArchiveError('verification_failed')
            card=json.loads(candidates[0].read_text())
            if not isinstance(card,dict) or card.get('cardId')!=card_id or manifest.get('cardId')!=card_id:
                raise ArchiveError('verification_failed')
            tracks=[t for chapter in card.get('content',{}).get('chapters',[]) for t in chapter.get('tracks',[])]
            audio=root/'audio_files'
            if not 1<=len(tracks)<=2000 or not audio.is_dir() or len([p for p in audio.rglob('*') if p.is_file()])!=len(tracks):
                raise ArchiveError('verification_failed')
            return {'cardId':card_id,'variant':'demo' if '[DEMO]' in filename else 'full',
                    'filename':filename,'bytes':size,'sha256':checksums['sha256'],'md5':checksums['md5'],
                    'driveFileId':file['id'],'driveVersion':str(latest['version']),'verifiedSha256':sha,
                    'index':{'title':str(card.get('title','Untitled'))[:240],'tracks':len(tracks)}}

    def readback(self,file,work,card_id,variant,index,expected_sha):
        restored=Path(work)/'drive-readback.7z'
        try:
            latest, checksums = self._download(file['id'], restored, expected_version=str(file['version']),
                                               expected_sha256=expected_sha, receipt_checksums=True)
            if not expected_sha:raise ArchiveError('verification_failed')
            sha = checksums['sha256']
            return {'cardId':card_id,'variant':variant,'filename':file['name'],'bytes':restored.stat().st_size,
                    'sha256':sha,'md5':checksums['md5'],'driveFileId':file['id'],'driveVersion':str(latest['version']),
                    'verifiedSha256':sha,'index':index}
        finally:restored.unlink(missing_ok=True)
