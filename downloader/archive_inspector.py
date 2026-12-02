"""Inspect legacy archives as data, sanitize copies, and preserve source files."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import zipfile

import py7zr
from PIL import Image
from runner import ArchiveError, digest, strip_source_tags, tag_audio
from archive_safety import create_verified_archive, safe_filename, MAX_BUILD_EXPANDED, MAX_BUILD_FILE
from privacy import redact_text, register_sensitive_values, scrub_json
from restoration import (MAP_NAME, AUDIO_SUFFIXES, verify_map, new_map, write_map, file_entry,
                         track_positions, visual_references, preserve_image, cover_png, retained_pointer, mapped_path)

MAX_EXPANDED=8*1024**3
MAX_MEMBERS=10000
MAX_FILE=1024**3
LARGE_TIME_THRESHOLD=4*1024**3
# Native .opus backups use the same Ogg container; normalized output stays .ogg.
AUDIO=AUDIO_SUFFIXES|{'.opus'}


def inspection_limits(source,*,fast_large=False):
    """Fresh large copies get bounded extra time; retained packing keeps its budget."""
    try:size=Path(source).stat().st_size
    except OSError:size=0
    return (2300,2400) if fast_large and size>=LARGE_TIME_THRESHOLD else (1100,1200)


def _safe_extract(archive_path,destination,maximum_expanded,maximum_file):
    destination=Path(destination)
    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path) as archive:
            members=archive.infolist();names=set();total=0
            if len(members)>MAX_MEMBERS:raise ArchiveError('resource_limit')
            for member in members:
                name=member.filename;parts=PurePosixPath(name).parts;canonical=str(PurePosixPath(name))
                mode=member.external_attr>>16
                if (member.orig_filename!=name or not parts or canonical!=name.rstrip('/') or name.startswith(('/','\\')) or '\\' in name or ':' in name or
                        any(part in ('..','.') for part in parts) or '\x00' in name or canonical in names or
                        stat.S_IFMT(mode) not in (0,stat.S_IFREG,stat.S_IFDIR)):
                    raise ArchiveError('unsafe_archive')
                names.add(canonical)
                if member.flag_bits&1:raise ArchiveError('encrypted_archive')
                if member.file_size<0 or member.file_size>maximum_file:raise ArchiveError('resource_limit')
                total+=member.file_size
            if total>maximum_expanded or shutil.disk_usage(destination.parent).free<total*2+128*1024**2:
                raise ArchiveError('resource_limit')
            archive.extractall(destination)
        return
    with py7zr.SevenZipFile(archive_path,'r') as archive:
        if archive.needs_password():raise ArchiveError('encrypted_archive')
        if len(archive.files)>MAX_MEMBERS:raise ArchiveError('resource_limit')
        total=0;names=set()
        for member in archive.files:
            name=member.filename
            parts=PurePosixPath(name).parts
            canonical=str(PurePosixPath(name))
            if (not parts or canonical!=name.rstrip('/') or name.startswith(('/','\\')) or '\\' in name or ':' in name or
                    any(part in ('..','.') for part in parts) or '\x00' in name or canonical in names or
                    member.is_symlink or member.is_junction or member.is_socket):
                raise ArchiveError('unsafe_archive')
            names.add(canonical)
            size=member.uncompressed or 0
            if size<0 or size>maximum_file:raise ArchiveError('resource_limit')
            total+=size
        free=shutil.disk_usage(destination.parent).free
        required=total*2+128*1024**2
        if total>maximum_expanded or free<required:
            print(json.dumps({'event':'archive.resource_limit','expanded_bytes':total,
                'expanded_limit_bytes':maximum_expanded,'free_bytes':free,'required_free_bytes':required}))
            raise ArchiveError('resource_limit')
        archive.extractall(destination)
    actual=0
    for path in destination.rglob('*'):
        info=path.lstat()
        if path.is_symlink() or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)) or info.st_nlink>1 and path.is_file():
            raise ArchiveError('unsafe_archive')
        if path.is_file():
            if info.st_size>maximum_file:raise ArchiveError('resource_limit')
            actual+=info.st_size
    if actual>maximum_expanded:raise ArchiveError('resource_limit')

def safe_extract(archive_path,destination):
    """Untrusted imported archives retain the original 8 GiB aggregate limit."""
    return _safe_extract(archive_path,destination,MAX_EXPANDED,MAX_FILE)


def verify_generated_archive(archive_path,destination):
    """Verify only runner-owned new builds within 16 GiB total and 2 GiB per file."""
    _safe_extract(archive_path,destination,MAX_BUILD_EXPANDED,MAX_BUILD_FILE)
    roots=list(Path(destination).iterdir())
    if len(roots)!=1 or not roots[0].is_dir():raise ArchiveError('verification_failed')
    verify_manifest(roots[0],required=True)



def verify_manifest(folder, required=False):
    manifest=folder/'manifest.json'
    if not manifest.exists():
        if required:raise ArchiveError('verification_failed')
        return
    if manifest.stat().st_size>4*1024**2:raise ArchiveError('resource_limit')
    try:
        files=json.loads(manifest.read_text())['files']
        actual={str(p.relative_to(folder)) for p in folder.rglob('*') if p.is_file() and p!=manifest}
        if set(files)!=actual:raise ArchiveError('verification_failed')
        verified_files = {}
        for name,entry in files.items():
            if name.startswith('/') or '..' in PurePosixPath(name).parts or '\\' in name:raise ArchiveError('unsafe_archive')
            path=folder/name
            size = path.stat().st_size
            if size != entry['bytes']:
                raise ArchiveError('verification_failed')
            sha256 = digest(path)
            if sha256 != entry['sha256']:
                raise ArchiveError('verification_failed')
            verified_files[name] = {'bytes': size, 'sha256': sha256}
        return verify_map(folder, files, verified_files=verified_files)
    except ArchiveError:raise
    except Exception:raise ArchiveError('verification_failed') from None


def text_fields(path):
    if not path.exists():return {}
    if path.stat().st_size>4*1024**2:raise ArchiveError('resource_limit')
    return {key.strip():value.strip() for key,value in re.findall(r'^([^\r\n:]+)::\s*(.*)$',path.read_text(encoding='utf-8-sig'),re.M)}


def without_notes(value):
    if isinstance(value,dict):return {key:without_notes(item) for key,item in value.items() if not re.search(r'(?i)note|contact|credential|account|owner|user|secret|token|password|address|phone|email',key)}
    if isinstance(value,list):return [without_notes(item) for item in value]
    return value


def natural(path):
    return [int(x) if x.isdigit() else x.casefold() for x in re.split(r'(\d+)',path.name)]


def sanitize_archive(source,work,*,fast_large=False):
    source=Path(source);work=Path(work);expanded=work/'expanded';expanded.mkdir()
    safe_extract(source,expanded)
    roots=list({p.parent for name in ('card.txt','card.json') for p in expanded.rglob(name)})
    if len(roots)!=1:raise ArchiveError('identity_conflict')
    root = roots[0]
    if (root / 'manifest.json').exists():
        previous_map = verify_manifest(root, required=True)
    else:
        previous_map = verify_map(root)
    fields=text_fields(root/'card.txt')
    card={};raw=None;raw_source=None
    for path in sorted(root.glob('*.json')):
        if path.name in {'manifest.json',MAP_NAME}:continue
        if path.stat().st_size>4*1024**2:raise ArchiveError('resource_limit')
        decoded=json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(decoded,dict):continue
        candidate=decoded.get('card') or decoded.get('props',{}).get('pageProps',{}).get('card') or (decoded if decoded.get('cardId') else None)
        if candidate:
            if card:raise ArchiveError('identity_conflict')
            card=candidate;raw=decoded;raw_source=path
    ids=set()
    if card.get('cardId'):ids.add(str(card['cardId']))
    if fields.get('CardID'):ids.add(fields['CardID'])
    filename_id=re.search(r'\[([A-Za-z0-9]{5})\](?:\s*\(\d{4}-\d{2}-\d{2}\))?(?:\s*\(\d+\))?\.(?:7z|zip)$',source.name,re.I)
    if filename_id:ids.add(filename_id[1])
    if len(ids)!=1 or not re.fullmatch(r'[A-Za-z0-9]{5}',next(iter(ids),'')):raise ArchiveError('identity_conflict')
    card_id=next(iter(ids))
    if str(card.get('content',{}).get('playbackType','')).lower() in {'radio','live','stream'}:raise ArchiveError('incomplete_archive')
    if raw:register_sensitive_values(raw)
    metadata=card.get('metadata') or {}
    title=redact_text(card.get('title') or fields.get('Title') or 'Untitled')
    author=redact_text(metadata.get('author') or fields.get('Author') or 'Unknown')
    category=redact_text(metadata.get('category') or fields.get('Category') or 'Unknown')
    from archive_labels import is_demo_archive, is_withdrawal_notice
    if is_withdrawal_notice(card):raise ArchiveError('incomplete_archive')
    tracks=[track for chapter in card.get('content',{}).get('chapters',[]) for track in chapter.get('tracks',[])]
    # Yoto labels finite podcast files as stream. Complete extracted files with
    # validated duration/count are inspectable; actual radio/live remains rejected.
    if any(str(track.get('type','')).lower() in {'radio','live'} for track in tracks):raise ArchiveError('incomplete_archive')
    audio=sorted((p for p in root.rglob('*') if p.is_file() and p.suffix.lower() in AUDIO),key=natural)
    if previous_map and all('path' in entry for entry in previous_map['audio']):
        mapped=[root/entry['path'] for entry in previous_map['audio']]
        if set(mapped)!=set(audio):raise ArchiveError('verification_failed')
        audio=mapped
    track_text=root/'tracks.txt'
    blocks=[]
    if track_text.exists():
        if track_text.stat().st_size>4*1024**2:raise ArchiveError('resource_limit')
        blocks=re.findall(r'(?ms)^TrackNumber::.*?(?=^TrackNumber::|\Z)',track_text.read_text(encoding='utf-8-sig'))
    expected=len(tracks) or len(blocks)
    if not audio or len(audio)>2000 or not expected or len(audio)!=expected:raise ArchiveError('incomplete_archive')
    if blocks and len(blocks)!=len(audio):raise ArchiveError('incomplete_archive')
    demo=is_demo_archive(source.name,metadata.get('description') or card.get('description') or fields.get('Description',''),user_id=card.get('userId'),verified_source=bool(raw and tracks),track_count=len(tracks))
    clean=work/'clean';clean.mkdir();folder=clean/safe_filename(title,limit=120);folder.mkdir()
    out_audio=folder/'audio_files';out_audio.mkdir();images=folder/'images';images.mkdir()
    public=without_notes(scrub_json(card)) if card else {'cardId':card_id,'title':title,'metadata':{'author':author,'category':category},'content':{'chapters':[]}}
    mapping=new_map('playlist.json')
    saved_images={}
    mapped_visuals={e['path'] for e in previous_map['visuals'] if 'path' in e} if previous_map else set()
    for image in sorted(p for p in root.rglob('*') if p.is_file() and (p.suffix.lower() in {'.png','.apng','.jpg','.jpeg','.gif','.webp'} or (root/'images') in p.parents or p.relative_to(root).as_posix() in mapped_visuals)):
        stem=images/(f'{len(saved_images):04d}-'+safe_filename(redact_text(image.stem),limit=140))
        output,mime=preserve_image(image,stem)
        saved_images[image.relative_to(root).as_posix()]=(output,mime)
    covers=[p for p,mime in saved_images.values() if 'cover' in p.stem.lower()]
    if previous_map:
        for pointer in ['/metadata/cover/imageL','/content/cover/imageL']:
            entry=next((e for e in previous_map['visuals'] if e['pointer']==pointer and 'path' in e),None)
            if entry:
                if entry['path'] not in saved_images:raise ArchiveError('verification_failed')
                covers=[saved_images[entry['path']][0]]
                break
    cover=cover_png(covers[0]) if covers else None
    used_images=set()
    if previous_map:
        for entry in previous_map['visuals']:
            pointer=entry['pointer']
            if pointer is not None and not retained_pointer(public,pointer):
                if 'path' not in entry:continue
                pointer=None
            replacement={'pointer':pointer,'status':entry['status'] if pointer is not None else 'unmapped'}
            if 'path' in entry:
                if entry['path'] not in saved_images:raise ArchiveError('verification_failed')
                output,mime=saved_images[entry['path']];used_images.add(entry['path'])
                replacement.update(mimeType=mime,**file_entry(folder,output))
            mapping['visuals'].append(replacement)
    else:
        mapping['visuals']=[{'pointer':pointer,'status':'unresolved'} for pointer,reference in visual_references(card) if retained_pointer(public,pointer)]
    for name,(output,mime) in saved_images.items():
        if name not in used_images:
            mapping['visuals'].append({'pointer':None,'status':'unmapped','mimeType':mime,**file_entry(folder,output)})
    positions=list(track_positions(public))
    inventory_path=root/'podcast-episodes.json'
    source_inventory=None;repacked_inventory=[]
    if inventory_path.is_file() and inventory_path!=raw_source:
        rows=json.loads(inventory_path.read_text(encoding='utf-8-sig'))
        if not isinstance(rows,list):raise ArchiveError('verification_failed')
        source_inventory={};episode_ids=set()
        for row in rows:
            if not isinstance(row,dict) or not re.fullmatch(r'[a-f0-9]{64}',str(row.get('id',''))):raise ArchiveError('verification_failed')
            name=row.get('memberPath');member=mapped_path(root,name)
            if row['id'] in episode_ids or name in source_inventory or member.stat().st_size!=row.get('bytes') or digest(member)!=row.get('sha256'):raise ArchiveError('verification_failed')
            episode_ids.add(row['id']);source_inventory[name]=row
        if set(source_inventory)!={p.relative_to(root).as_posix() for p in audio}:raise ArchiveError('verification_failed')
    lines=[];padding=len(str(len(audio)));duration=0
    for number,path in enumerate(audio,1):
        info=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration,format_name','-of','json',str(path)],timeout=30,stderr=subprocess.DEVNULL))
        if float(info.get('format',{}).get('duration',0))<=0:raise ArchiveError('incomplete_archive')
        # Backups can label Ogg Opus files as .mp3. Match the actual container
        # before remuxing so metadata removal never requires audio transcoding.
        formats=set(info['format'].get('format_name','').split(','))
        suffix=next((extension for container,extension in [('mp3','.mp3'),('ogg','.ogg'),('aac','.aac'),('mp4','.m4a'),('wav','.wav')] if container in formats),None)
        if not suffix:raise ArchiveError('media_format_unsupported')
        duration+=float(info['format']['duration'])
        track=tracks[number-1] if tracks else dict(re.findall(r'^([^\r\n:]+)::\s*(.*)$',blocks[number-1],re.M))
        track_title=redact_text(track.get('title') or track.get('Title') or path.stem)
        name=safe_filename(f'{number:0{padding}d} - {track_title}',limit=160)+suffix
        output=out_audio/name;shutil.copyfile(path,output)
        strip_source_tags(output);tag_audio(output,track_title,author,title,category,number,len(audio),cover)
        position=positions[number-1] if positions else {'chapterIndex':None,'trackIndex':None,'chapterKey':None,'trackKey':None}
        status=previous_map['audio'][number-1]['status'] if previous_map and all('path' in e for e in previous_map['audio']) else 'legacy_order_unverified'
        entry=file_entry(folder,output)
        mapping['audio'].append({**position,'status':status,**entry})
        if source_inventory is not None:
            original=source_inventory[path.relative_to(root).as_posix()]
            row=without_notes(scrub_json({k:original[k] for k in ['id','title','releasedAt','releaseDate'] if k in original}))
            repacked_inventory.append({**row,'memberPath':entry['path'],'sha256':entry['sha256'],'bytes':entry['bytes']})
        lines.append(f'TrackNumber:: {number:0{padding}d}\nTitle:: {track_title}\nDuration:: {info["format"]["duration"]}')
    (folder/'tracks.txt').write_text('\n\n'.join(lines)+'\n',encoding='utf-8')
    allowed={'Title':title,'Author':author,'CardID':card_id,'Category':category}
    for key in ['Description','Languages','Version','CreatedAt','UpdatedAt']:
        if key in fields:allowed[key]=redact_text(fields[key])
    (folder/'card.txt').write_text('\n'.join(f'{key}:: {value}' for key,value in allowed.items())+'\n',encoding='utf-8')
    (folder/'playlist.json').write_text(json.dumps(public,indent=2),encoding='utf-8')
    if source_inventory is not None:
        (folder/'podcast-episodes.json').write_text(json.dumps(repacked_inventory,indent=2),encoding='utf-8')
    for name,keys in {
        'playlist-version.json':['id','number','fingerprint'],
        'source-snapshot.json':['sha256','label','sourceUpdatedAt','playlistDurationSeconds','trackCount','kind']
    }.items():
        evidence=root/name
        if evidence.is_file() and evidence!=raw_source:
            decoded=json.loads(evidence.read_text(encoding='utf-8-sig'))
            if not isinstance(decoded,dict):raise ArchiveError('verification_failed')
            retained=without_notes(scrub_json({k:decoded[k] for k in keys if k in decoded}))
            (folder/name).write_text(json.dumps(retained,indent=2),encoding='utf-8')
    write_map(folder,mapping)
    files={str(p.relative_to(folder)):{'sha256':digest(p),'bytes':p.stat().st_size} for p in sorted(folder.rglob('*')) if p.is_file()}
    (folder/'manifest.json').write_text(json.dumps({'version':1,'cardId':card_id,'files':files},indent=2),encoding='utf-8')
    for path in folder.rglob('*'):os.utime(path,(0,0),follow_symlinks=False)
    os.utime(folder,(0,0))
    # Copy counters belong to the source download, not the published archive.
    stem=re.sub(r'(?:\s+\(\d+\))+$','',redact_text(source.stem))
    if not demo:stem=re.sub(r'\[DEMO\]','',stem,flags=re.I)
    if f'[{card_id}]' not in stem:stem+=f'[{card_id}]'
    if demo and '[DEMO]' not in stem:stem=stem.replace(f'[{card_id}]',f'[DEMO][{card_id}]')
    filename=safe_filename(stem,limit=230)+'.7z'
    # The downloaded original may have this exact name. Keep output separate
    # so atomic no-overwrite publication does not append a copy counter.
    archives=work/'sanitized';archives.mkdir()
    archive=Path(create_verified_archive(folder,archives/filename,**({'fast_large':True} if fast_large else {})))
    verification=work/'verify';verification.mkdir();safe_extract(archive,verification)
    verify_manifest(verification/folder.name,required=True)
    raw_path=None
    if raw:
        raw_path=work/'original-playlist.json';shutil.copyfile(raw_source,raw_path);raw_path.chmod(0o600)
    with open(archive,'rb') as handle:md5=hashlib.file_digest(handle,'md5').hexdigest()
    return {'path':str(archive),'rawMetadata':str(raw_path) if raw_path else None,'cardId':card_id,
            'variant':'demo' if demo else 'full','sha256':digest(archive),'md5':md5,'bytes':archive.stat().st_size,
            'sourceSha256':digest(source),'title':title,'tracks':len(audio),
            'index':{'title':title[:240],'tracks':len(audio),'author':author[:500],'category':category[:100],'duration':duration}}


def inspect_archive(source,work,*,fast_large=False):
    result=Path(work)/'inspection.json'
    command=[sys.executable,str(Path(__file__).resolve()),'--inspect',str(source),str(work)]
    if fast_large:command.append('--fast-large')
    cpu_seconds,wall_seconds=inspection_limits(source,fast_large=fast_large)
    if wall_seconds>1200:print(json.dumps({'event':'archive.inspection_budget','cpu_seconds':cpu_seconds,'wall_seconds':wall_seconds}))
    try:
        completed=subprocess.run(command,timeout=wall_seconds,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if not result.exists():
            if completed.returncode in {-signal.SIGKILL,-signal.SIGXCPU}:raise ArchiveError('resource_limit')
            raise ArchiveError('unsafe_archive')
        data=json.loads(result.read_text())
        if completed.returncode or data.get('error'):raise ArchiveError(data.get('error','processing_failed'))
        return data
    except subprocess.TimeoutExpired:raise ArchiveError('resource_limit') from None


if __name__=='__main__':
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE,(MAX_EXPANDED,MAX_EXPANDED))
    if sys.platform=='linux':resource.setrlimit(resource.RLIMIT_AS,(2*1024**3,2*1024**3))
    cpu_seconds,_=inspection_limits(sys.argv[2],fast_large='--fast-large' in sys.argv[4:])
    resource.setrlimit(resource.RLIMIT_CPU,(cpu_seconds,cpu_seconds))
    result=Path(sys.argv[3])/'inspection.json'
    try:
        output=sanitize_archive(sys.argv[2],sys.argv[3],fast_large='--fast-large' in sys.argv[4:]);code=0
    except Exception as error:
        output={'error':error.code if isinstance(error,ArchiveError) else 'unsafe_archive'};code=1
    result.write_text(json.dumps(output),encoding='utf-8');result.chmod(0o600)
    raise SystemExit(code)
