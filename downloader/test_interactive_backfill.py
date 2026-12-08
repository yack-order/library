import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from archive_errors import ArchiveError
from archive_inspector import safe_extract, verify_manifest
from interactive_backfill import behavior, repack, run_repack
from storage_runner import backfill_interactive

SHA = 'a' * 64


class InteractiveBackfillTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.card = {
            'cardId': 'abc12', 'title': 'Interactive', 'privateToken': 'private-account-token',
            'content': {'playbackType': 'interactive', 'config': {'disableTrackNav': True}, 'chapters': [
                {'key': 'intro', 'tracks': [
                    {'key': 'first', 'title': 'Introduction', 'duration': 8,
                     'trackUrl': 'https://audio.example/path?secret=abc',
                     'events': {'onLhb': {'cmd': 'goto', 'params': {'trackKey': 'second'}},
                                'onEnd': {'cmd': 'stop'}}},
                    {'key': 'second', 'title': 'The End', 'duration': 6,
                     'events': {'onRhb': {'cmd': 'goto', 'params': {'trackKey': 'first'}}}},
                ]}
            ]},
        }

    def archive(self, card, *, pin=None, ambiguous=False, extra=None, metadata="", tracks_text=None):
        original = self.root / 'legacy.7z'
        with zipfile.ZipFile(original, 'w') as archive:
            archive.writestr('Interactive/card.txt', 'CardID:: abc12\n' + metadata)
            if tracks_text is not None:
                archive.writestr('Interactive/tracks.txt', tracks_text)
            if card is not None:
                archive.writestr('Interactive/card.json', json.dumps({'card': card}))
            if pin:
                archive.writestr('Interactive/source-snapshot.json', json.dumps({'sha256': pin}))
            archive.writestr('Interactive/audio_files/01 - Introduction.mp3', b'first audio')
            archive.writestr(
                'Interactive/audio_files/' + ('01 - The End.mp3' if ambiguous else '02 - The End.mp3'),
                b'second audio',
            )
            if extra:
                archive.writestr('Interactive/' + extra, b'keep me')
        return original

    def test_inspection_and_repack_keep_media_and_behavior(self):
        original = self.archive(self.card)
        original_digest = hashlib.sha256(original.read_bytes()).hexdigest()
        preview = run_repack(original,self.root / 'preview','abc12','inspect',None)
        self.assertEqual(preview, {'outcome': 'repairable', 'tracks': 2, 'evidence': 'embedded_playlist'})
        self.assertFalse(list((self.root / 'preview').glob('*.7z')))
        result = run_repack(original,self.root / 'apply','abc12','apply',None)
        output = self.root / 'standalone'
        output.mkdir()
        safe_extract(result['archive'],output)
        folder = output / 'Interactive'
        mapping = verify_manifest(folder,required=True)
        clean = json.loads((folder / 'playlist.json').read_bytes())
        self.assertEqual(behavior(clean),behavior(self.card))
        self.assertNotIn('private-account-token',json.dumps(clean))
        self.assertNotIn('https://audio.example',json.dumps(clean))
        self.assertEqual([(folder / row['path']).read_bytes() for row in mapping['audio']], [b'first audio',b'second audio'])
        self.assertTrue(all(row['status']=='verified' for row in mapping['audio']))
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(),original_digest)
        done = run_repack(result['archive'],self.root / 'verified','abc12','inspect',None)
        self.assertEqual(done['outcome'],'already_complete')

    def test_missing_metadata_requires_an_exact_pinned_snapshot(self):
        original = self.archive(None,pin=SHA)
        missing = run_repack(original,self.root / 'preview','abc12','inspect',{'sha256':'b'*64,'card':self.card})
        self.assertEqual(missing,{'outcome':'missing_logic','snapshotSha':SHA})
        verified = run_repack(original,self.root / 'matched','abc12','apply',{'sha256':SHA,'card':self.card})
        self.assertEqual(verified['evidence'],'pinned_snapshot')

    def test_uses_checksum_verified_object_binding_when_no_pin_file_exists(self):
        original = self.archive(None)
        bound = {'id':'edition','fingerprint':SHA,'card':self.card,
                 'archiveSha256':hashlib.sha256(original.read_bytes()).hexdigest()}
        result = run_repack(original,self.root / 'edition','abc12','inspect',bound)
        self.assertEqual(result,{'outcome':'repairable','tracks':2,'evidence':'pinned_snapshot'})
        bound['archiveSha256']='b'*64
        result = run_repack(original,self.root / 'changed','abc12','inspect',bound)
        self.assertEqual(result,{'outcome':'missing_logic'})

    def test_reviewed_revision_requires_exact_archive_identity_and_track_order(self):
        card = copy.deepcopy(self.card)
        card['content']['version'] = '1'
        card['createdAt'] = '2025-06-01T12:00:00.000Z'
        card['updatedAt'] = '2025-06-02T12:00:00.000Z'
        metadata = (
            f"Version:: 1\nCreatedAt:: {card['createdAt']}\nUpdatedAt:: {card['updatedAt']}\n"
        )
        timings = (
            'TrackNumber:: 01\nTitle:: Introduction\nDuration:: 8.25\n\n'
            'TrackNumber:: 02\nTitle:: The End\nDuration:: 5.75\n'
        )
        original = self.archive(None, metadata=metadata, tracks_text=timings)
        snapshot = {'sha256': SHA, 'card': card, 'reviewedRevision': True}
        snapshot['archiveSha256'] = hashlib.sha256(original.read_bytes()).hexdigest()
        preview = run_repack(original, self.root / 'review', 'abc12', 'inspect', snapshot)
        self.assertEqual(preview, {'outcome':'repairable','tracks':2,'evidence':'reviewed_revision'})

        applied = run_repack(original, self.root / 'repaired', 'abc12', 'apply', snapshot)
        output = self.root / 'verified-revision'
        output.mkdir()
        safe_extract(applied['archive'], output)
        folder = output / 'Interactive'
        pin = json.loads((folder / 'source-snapshot.json').read_bytes())
        self.assertEqual(pin, {'sha256': SHA, 'sourceUpdatedAt': card['updatedAt'], 'trackCount': 2})
        mapping = verify_manifest(folder, required=True)
        clean = json.loads((folder / 'playlist.json').read_bytes())
        self.assertEqual(behavior(clean), behavior(card))
        self.assertNotIn('private-account-token', json.dumps(clean))
        self.assertEqual([row['trackKey'] for row in mapping['audio']], ['first', 'second'])
        self.assertEqual([(folder / row['path']).read_bytes() for row in mapping['audio']],
                         [b'first audio', b'second audio'])

        unbound = {**snapshot, 'archiveSha256': 'b' * 64}
        result = run_repack(original, self.root / 'wrong-sha', 'abc12', 'inspect', unbound)
        self.assertEqual(result, {'outcome':'missing_logic'})
        wrong_source = {**snapshot, 'card': {**card, 'updatedAt': '2025-06-03T12:00:00.000Z'}}
        result = run_repack(original, self.root / 'wrong-revision', 'abc12', 'inspect', wrong_source)
        self.assertEqual(result, {'outcome':'missing_logic'})
        for label, archive in [
            ('wrong-duration', {'tracks_text': timings.replace('5.75', '8.25')}),
            ('ambiguous-audio', {'ambiguous': True}),
        ]:
            original = self.archive(None, **({'metadata':metadata, 'tracks_text':timings} | archive))
            snapshot['archiveSha256'] = hashlib.sha256(original.read_bytes()).hexdigest()
            result = run_repack(original, self.root / label, 'abc12', 'inspect', snapshot)
            self.assertEqual(result, {'outcome':'missing_logic'})

    def test_holds_ambiguous_audio_and_unsupported_members(self):
        original = self.archive(self.card,ambiguous=True)
        result = run_repack(original,self.root / 'ambiguous','abc12','apply',None)
        self.assertEqual(result,{'outcome':'unverified_audio'})
        original = self.archive(self.card,extra='supplements/video.mp4')
        result = run_repack(original,self.root / 'supplements','abc12','apply',None)
        self.assertEqual(result,{'outcome':'unsupported_members'})

    def test_holds_branching_that_changes_during_privacy_filtering(self):
        changed = copy.deepcopy(self.card)
        changed['content']['chapters'][0]['tracks'][0]['events']['onLhb']['params']['accessToken']='sensitive'
        original = self.archive(changed)
        result = run_repack(original,self.root / 'unsafe','abc12','apply',None)
        self.assertEqual(result,{'outcome':'unsafe_logic'})

    def test_wrong_card_is_rejected(self):
        original=self.archive({**self.card,'cardId':'other'})
        with self.assertRaises(ArchiveError) as error:
            run_repack(original,self.root / 'incorrect','abc12','inspect',None)
        self.assertEqual(error.exception.code,'identity_conflict')

    def test_retained_upload_checkpoint_is_passed_through(self):
        driver=Mock()
        client=Mock()
        archive=self.root / 'packed.7z'
        archive.write_bytes(b'archive')
        driver.download.return_value={'parents':['private-drive-folder']}
        driver.upload.return_value={'receipt':'retained'}
        original=self.archive(self.card)
        source={
            'object':{'filename':original.name,'drive_file_id':'file','drive_version':'1',
                      'bytes':original.stat().st_size,'sha256':hashlib.sha256(original.read_bytes()).hexdigest(),
                      'card_id':'abc12','variant':'full','index_json':'{"title":"Interactive","tracks":2}'},
            'runtimeToken':'private-credential','folder':'private-drive-folder','mode':'apply',
            'checkpoint':{'uploadedFile':'acknowledged-upload'},
        }
        result={'outcome':'repairable','tracks':2,'evidence':'embedded_playlist','archive':str(archive)}
        work=self.root / 'runner'
        work.mkdir()
        def fetch(_id,path,**_kwargs):
            path.write_bytes(original.read_bytes())
            return {'parents':['private-drive-folder']}
        driver.download.side_effect=fetch
        with (patch('storage_runner.Drive',return_value=driver), patch('interactive_backfill.run_repack',return_value=result),
              patch.dict('os.environ',{'TOYO_ARCHIVE_JOB':'job'})):
            backfill_interactive(client,source,work)
        self.assertEqual(driver.upload.call_args.args[-1],source['checkpoint'])
        client.call.assert_called_once_with('interactive-result',{'finding':result,'receipt':{'receipt':'retained'}})
