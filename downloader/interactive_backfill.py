"""Inspect a retained archive and add interactive metadata without changing media."""
import json
from pathlib import Path
import re
from shutil import copyfile
import signal
import subprocess
import sys

from archive_errors import ArchiveError
from archive_inspector import AUDIO, MAX_EXPANDED, inspection_limits, safe_extract, text_fields, verify_generated_archive, verify_manifest
from archive_safety import create_verified_archive, safe_filename
from privacy import register_sensitive_values, scrub_json
from restoration import (AUDIO_SUFFIXES, MAP_NAME, checksum, file_entry, image_info, mapped_path, new_map, retained_pointer,
                         track_positions, verify_map, write_map)

PLAYLIST = 'playlist.json'
MAX_JSON = 4 * 1024**2
BRANCH_EVENTS = {'onLhb', 'onRhb', 'onEnd'}
VISUAL_SUFFIXES = {'.png', '.apng', '.jpg', '.jpeg', '.gif', '.webp'}
EVIDENCE = {'playlist-version.json', 'source-snapshot.json'}


def read_json(path):
    if path.stat().st_size > MAX_JSON:
        raise ArchiveError('resource_limit')
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (ValueError, UnicodeError):
        raise ArchiveError('verification_failed') from None


def card_from(value, card_id):
    if not isinstance(value, dict):
        return None
    card = value.get('card')
    if card is None:
        props = value.get('props')
        page = props.get('pageProps') if isinstance(props, dict) else None
        card = page.get('card') if isinstance(page, dict) else value
    if not isinstance(card, dict) or not card.get('cardId'):
        return None
    if card['cardId'] != card_id:
        raise ArchiveError('identity_conflict')
    return card


def playlist_tracks(card):
    if not card or not isinstance(card.get('content'), dict):
        return []
    chapters = card['content'].get('chapters', [])
    if not isinstance(chapters, list):
        raise ArchiveError('verification_failed')
    tracks = []
    for chapter in chapters:
        if not isinstance(chapter, dict) or not isinstance(chapter.get('tracks', []), list):
            raise ArchiveError('verification_failed')
        for track in chapter.get('tracks', []):
            if not isinstance(track, dict):
                raise ArchiveError('verification_failed')
            tracks.append(track)
    if len(tracks) > 2000:
        raise ArchiveError('resource_limit')
    return tracks


def behavior(card):
    if not card:
        return None
    content = card.get('content') or {}
    chapters = content.get('chapters') or []
    return (
        content.get('playbackType'), content.get('config'), content.get('editSettings'),
        content.get('events'), content.get('transitions'),
        [(chapter.get('key'), chapter.get('events'), chapter.get('transitions'),
          [(track.get('key'), track.get('events'), track.get('transitions'))
           for track in chapter.get('tracks', [])]) for chapter in chapters],
    )


def has_rules(card):
    tracks = playlist_tracks(card)
    if not tracks:
        return False
    content = card['content']
    return any(
        isinstance(item.get('events'), dict)
        and any(item['events'].get(key) for key in BRANCH_EVENTS)
        for item in [content, *content.get('chapters', []), *tracks]
    )


def resolved_audio(root, card, old_map, audio):
    tracks = playlist_tracks(card)
    if len(tracks) != len(audio):
        return None
    if old_map and all(entry['status'] == 'verified' for entry in old_map['audio']):
        paths = [mapped_path(root, entry['path']) for entry in old_map['audio']]
        return paths if len(paths) == len(audio) and set(paths) == set(audio) else None
    # The exact archived playlist can demonstrate order from its local media references.
    references = [track.get('trackUrl') for track in tracks]
    paths = {path.relative_to(root).as_posix(): path for path in audio}
    if all(isinstance(ref, str) and ref in paths for ref in references) and len(set(references)) == len(audio):
        return [paths[ref] for ref in references]
    # Legacy filenames are evidence only when both their explicit position and title
    # corroborate the exact playlist already packaged with this audio.
    by_number = {}
    for path in audio:
        match = re.fullmatch(r'([0-9]+) - (.+)', path.stem)
        if not match or int(match[1]) in by_number:
            return None
        by_number[int(match[1])] = path
    if set(by_number) != set(range(1, len(audio) + 1)):
        return None
    result = []
    for number, track in enumerate(tracks, 1):
        path = by_number[number]
        title = track.get('title')
        if not isinstance(title, str) or not title.strip():
            return None
        label = path.stem.split(' - ', 1)[0]
        if path.stem != safe_filename(f'{label} - {title}', limit=160):
            return None
        result.append(path)
    return result


def same_track_positions(left, right):
    return (
        list(track_positions(left)) == list(track_positions(right))
        and [(t.get('title'), t.get('duration')) for t in playlist_tracks(left)]
        == [(t.get('title'), t.get('duration')) for t in playlist_tracks(right)]
    )


def read_archive(source, work, card_id):
    extracted = work / 'extracted'
    extracted.mkdir()
    safe_extract(source, extracted)
    members = list(extracted.iterdir())
    root = members[0] if len(members) == 1 and members[0].is_dir() else extracted
    for name in ('card.txt', 'tracks.txt'):
        if (root / name).exists() and not (root / name).is_file():
            raise ArchiveError('unsafe_archive')
    fields = text_fields(root / 'card.txt')
    if fields.get('CardID') not in (None, card_id):
        raise ArchiveError('identity_conflict')
    old_map = verify_manifest(root) if (root / 'manifest.json').is_file() else verify_map(root)
    candidates = []
    for path in sorted(root.glob('*.json')):
        if path.name not in {'manifest.json', MAP_NAME, *EVIDENCE} and path.is_file():
            card = card_from(read_json(path), card_id)
            if card:
                candidates.append((path, card))
    if len(candidates) > 1:
        raise ArchiveError('identity_conflict')
    return root, old_map, candidates[0] if candidates else (None, None)


def reviewed_revision_audio(source, root, candidate, snapshot, audio):
    sha = snapshot.get('sha256')
    if not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha):
        return None
    if checksum(source) != snapshot.get('archiveSha256'):
        return None
    fields = text_fields(root / 'card.txt')
    version = candidate['content'].get('version')
    if type(version) not in (str, int) or fields.get('Version') != str(version):
        return None
    for field, key in [('CardID', 'cardId'), ('CreatedAt', 'createdAt'), ('UpdatedAt', 'updatedAt')]:
        if not candidate.get(key) or fields.get(field) != candidate[key]:
            return None
    tracks = root / 'tracks.txt'
    if not tracks.is_file() or tracks.stat().st_size > 4 * 1024**2:
        return None
    rows = re.findall(
        r'(?m)^TrackNumber:: ([0-9]+)\r?\nTitle:: [^\r\n]+\r?\nDuration:: ([0-9]+(?:\.[0-9]+)?)\r?$',
        tracks.read_text(encoding='utf-8-sig'),
    )
    playlist = playlist_tracks(candidate)
    if len(rows) != len(playlist):
        return None
    for position, ((number, duration), track) in enumerate(zip(rows, playlist), 1):
        expected = track.get('duration')
        if int(number) != position or type(expected) not in (int, float):
            return None
        if not 0 <= abs(float(duration) - expected) <= 0.5:
            return None
    return resolved_audio(root, candidate, None, audio)


def repack(source, work, card_id, *, snapshot=None, apply=False):
    root, old_map, (embedded_path, embedded) = read_archive(source, work, card_id)
    audio = sorted(path for path in root.rglob('*') if path.is_file() and path.suffix.lower() in AUDIO)
    chosen, associations = embedded, resolved_audio(root, embedded, old_map, audio)
    evidence = 'embedded_playlist'
    if not has_rules(chosen):
        if snapshot:
            candidate = card_from(snapshot.get('card'), card_id)
            pin_name = 'playlist-version.json' if snapshot.get('fingerprint') else 'source-snapshot.json'
            pin_file = root / pin_name
            pin = read_json(pin_file) if pin_file.is_file() else None
            pinned = isinstance(pin, dict) and (
                (pin.get('fingerprint'), pin.get('id')) == (snapshot.get('fingerprint'), snapshot.get('id'))
                if pin_name == 'playlist-version.json' else pin.get('sha256') == snapshot.get('sha256')
            )
            if pin is None and snapshot.get('fingerprint') and snapshot.get('archiveSha256'):
                # A stored edition can independently bind its snapshot to the
                # precise verified archive when the archive predates pin files.
                pinned = checksum(source) == snapshot['archiveSha256']
            if has_rules(candidate) and pinned:
                matching = associations if embedded and same_track_positions(embedded, candidate) else None
                if not playlist_tracks(embedded):
                    matching = resolved_audio(root, candidate, None, audio)
                if matching:
                    chosen, associations, evidence = candidate, matching, 'pinned_snapshot'
            if (not has_rules(chosen) and snapshot.get('reviewedRevision') is True
                    and not any((root / name).exists() for name in EVIDENCE)
                    and not playlist_tracks(embedded) and has_rules(candidate)):
                matching = reviewed_revision_audio(source, root, candidate, snapshot, audio)
                if matching:
                    chosen, associations, evidence = candidate, matching, 'reviewed_revision'
        if not has_rules(chosen):
            pin_file = root / 'source-snapshot.json'
            if pin_file.is_file():
                pin = read_json(pin_file)
                sha = pin.get('sha256') if isinstance(pin, dict) else None
                if isinstance(sha, str) and re.fullmatch(r'[a-f0-9]{64}', sha):
                    return {'outcome': 'missing_logic', 'snapshotSha': sha}
            return {'outcome': 'missing_logic'}
    if not associations or any(path.suffix.lower() not in AUDIO_SUFFIXES for path in associations):
        return {'outcome': 'unverified_audio'}
    prior_complete = (
        embedded_path == root / PLAYLIST and chosen is embedded and old_map
        and (root / 'manifest.json').is_file()
        and all(entry['status'] == 'verified' for entry in old_map['audio'])
    )
    if prior_complete:
        return {'outcome': 'already_complete', 'tracks': len(audio), 'evidence': evidence}

    known_text = {embedded_path, *(root / name for name in {'card.txt', 'tracks.txt', MAP_NAME, 'manifest.json', *EVIDENCE})}
    if any(p not in known_text and p.suffix.lower() not in AUDIO_SUFFIXES | VISUAL_SUFFIXES
           for p in root.rglob('*') if p.is_file()):
        return {'outcome': 'unsupported_members'}
    register_sensitive_values(chosen)
    clean = scrub_json(chosen)
    if behavior(chosen) != behavior(clean):
        return {'outcome': 'unsafe_logic'}
    result = {'outcome': 'repairable', 'tracks': len(audio), 'evidence': evidence}
    if not apply:
        return result

    # Reuse verified associations where present. Give older media the expected
    # archive layout while retaining every audio and image file byte for byte.
    output = work / 'content' / safe_filename(clean.get('title'), limit=120)
    output.mkdir(parents=True)
    mapping = new_map(PLAYLIST)
    for number, (position, original) in enumerate(zip(track_positions(clean), associations), 1):
        target = output / 'audio_files' / (f'{number:04d}' + original.suffix.lower())
        if target.exists() or target.suffix.lower() not in AUDIO_SUFFIXES:
            raise ArchiveError('identity_conflict')
        target.parent.mkdir(exist_ok=True)
        copyfile(original, target)
        entry = file_entry(output, target)
        mapping['audio'].append({**position, 'status': 'verified', **entry})
    visuals = {}
    for path in sorted(root.rglob('*')):
        if path.is_file() and path.suffix.lower() in VISUAL_SUFFIXES:
            extension, mime = image_info(path)
            name = ('cover' if path.stem.casefold() == 'cover' else f'visual-{len(visuals):04d}') + extension
            target = output / 'images' / name
            target.parent.mkdir(exist_ok=True)
            if target.exists():
                raise ArchiveError('identity_conflict')
            copyfile(path, target)
            visuals[path.relative_to(root).as_posix()] = {'mimeType': mime, **file_entry(output, target)}
    mapped_visuals = set()
    if old_map:
        for entry in old_map['visuals']:
            pointer = entry['pointer']
            if entry.get('path') in visuals and retained_pointer(clean, pointer):
                mapped_visuals.add(entry['path'])
                mapping['visuals'].append({'pointer': pointer, 'status': 'verified', **visuals[entry['path']]})
    for path, entry in visuals.items():
        if path not in mapped_visuals:
            mapping['visuals'].append({'pointer': None, 'status': 'unmapped', **entry})
    (output / PLAYLIST).write_text(json.dumps(clean, indent=2), encoding='utf-8')
    for name, fields in {
        'playlist-version.json': ('id', 'number', 'fingerprint'),
        'source-snapshot.json': ('sha256', 'label', 'sourceUpdatedAt', 'playlistDurationSeconds', 'trackCount', 'kind'),
    }.items():
        old = root / name
        if old.is_file():
            value = read_json(old)
            if not isinstance(value, dict):
                raise ArchiveError('verification_failed')
            (output / name).write_text(json.dumps(scrub_json({k: value[k] for k in fields if k in value}), indent=2), encoding='utf-8')
    if evidence == 'reviewed_revision':
        pin = {'sha256': snapshot['sha256'], 'sourceUpdatedAt': clean['updatedAt'], 'trackCount': len(audio)}
        (output / 'source-snapshot.json').write_text(json.dumps(pin, indent=2), encoding='utf-8')
    title = str(clean.get('title') or '').splitlines()
    (output / 'card.txt').write_text(f'Title:: {" ".join(title)}\nCardID:: {card_id}\n', encoding='utf-8')
    write_map(output, mapping)
    files = {p.relative_to(output).as_posix(): file_entry(output, p) for p in sorted(output.rglob('*')) if p.is_file()}
    for entry in files.values():
        del entry['path']
    (output / 'manifest.json').write_text(json.dumps({'version': 1, 'cardId': card_id, 'files': files}, indent=2), encoding='utf-8')
    archive = Path(create_verified_archive(output, work / 'repacked.7z', reproducible=True))
    check = work / 'verification'
    check.mkdir()
    verify_generated_archive(archive, check)
    return {**result, 'archive': str(archive)}


def run_repack(source, work, card_id, mode, snapshot):
    work.mkdir()
    result = work / 'backfill.json'
    _, wall_seconds = inspection_limits(source, fast_large=True)
    try:
        process = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), str(source), str(work), card_id, mode],
            input=json.dumps(snapshot), text=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=wall_seconds,
        )
    except subprocess.TimeoutExpired:
        raise ArchiveError('resource_limit') from None
    if not result.is_file():
        raise ArchiveError('resource_limit' if process.returncode in {-signal.SIGKILL, -signal.SIGXCPU} else 'verification_failed')
    data = read_json(result)
    if process.returncode:
        raise ArchiveError(data.get('error', 'verification_failed'))
    return data


if __name__ == '__main__':
    import resource
    archive, directory, card_id, mode = sys.argv[1:]
    cpu_seconds, _ = inspection_limits(archive, fast_large=True)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_EXPANDED, MAX_EXPANDED))
    if sys.platform == 'linux':
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    result = Path(directory) / 'backfill.json'
    code = 0
    try:
        snapshot = json.load(sys.stdin)
        data = repack(Path(archive), Path(directory), card_id, snapshot=snapshot, apply=mode == 'apply')
    except Exception as error:
        data = {'error': error.code if isinstance(error, ArchiveError) else 'verification_failed'}
        code = 1
    result.write_text(json.dumps(data), encoding='utf-8')
    raise SystemExit(code)
