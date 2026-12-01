"""Synthetic offline verification: no playlists or provider uploads are used."""
import copy
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import runpy
import tempfile
import unittest
from unittest.mock import patch, Mock
import py7zr
from mutagen.id3 import ID3
import runner

class ArchiveTests(unittest.TestCase):
    def test_capture_budget_counts_each_image_and_track_once(self):
        raw = {
            'title': 'Example',
            'metadata': {'cover': {'imageL': 'https://media.test/cover'}, 'icon': 'https://media.test/icon'},
            'content': {'chapters': [{'tracks': [{'trackUrl': 'https://media.test/audio'}]}]},
        }

        def download(url, path, **kwargs):
            path.write_bytes(b'123')
            return 'audio/mpeg'

        for maximum, error, requests in [(5, 'resource_limit', 2), (8, 'media_failed', 3), (9, None, 3)]:
            with (
                self.subTest(maximum=maximum), tempfile.TemporaryDirectory() as temporary,
                patch.object(runner, 'MAX_BUILD_EXPANDED', maximum),
                patch.object(runner, 'stream_file', side_effect=download) as stream,
            ):
                if error:
                    with self.assertRaises(runner.ArchiveError) as caught:
                        runner.capture_space_media({'card': raw}, Path(temporary))
                    self.assertEqual(caught.exception.code, error)
                else:
                    captures, hashes = runner.capture_space_media({'card': raw}, Path(temporary))
                    self.assertEqual(set(captures), {'image:0', 'image:1', 'audio:0'})
                    self.assertEqual(set(hashes), set(captures))
                self.assertEqual(stream.call_count, requests)

    def test_build_budget_uses_final_tagged_sizes_and_counts_replacements(self):
        titles = ['Episode', 'Episode', 'Episode [' + 'a'*64 + ']']
        raw = {'cardId': 'abc12', 'title': 'Café', 'content': {'chapters': [{'tracks': [
            {'title': title, 'trackUrl': 'https://media.test/audio'} for title in titles
        ]}]}}
        public = copy.deepcopy(raw)
        for track in public['content']['chapters'][0]['tracks']:
            del track['trackUrl']
        source = {'card': raw, 'publicCard': public}
        podcast = {'volume': 1, 'episodes': [
            {'id': initial*64, 'releaseDate': '2026-11-13', 'title': title}
            for initial, title in zip('abc', titles)
        ]}

        def download(url, path, **kwargs):
            path.write_bytes(b'x')
            return 'audio/mpeg'

        def tag(path, *args):
            path.write_bytes(b'a' * 64)

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(runner, 'stream_file', side_effect=download) as stream,
            patch.object(runner, 'strip_source_tags'), patch.object(runner, 'tag_audio', side_effect=tag),
            patch.object(runner, 'create_verified_archive', return_value='archive.7z') as pack,
        ):
            root = Path(temporary)
            baseline = root / 'baseline'
            baseline.mkdir()
            runner.build_archive(source, baseline)
            folder = baseline / 'Café'
            metadata_bytes = sum((folder / name).stat().st_size for name in ['playlist.json', 'card.txt'])
            pack.reset_mock()

            for name, maximum, build_source, error, requests in [
                ('growth', metadata_bytes + 63, source, 'media_failed', 1),
                ('collision', metadata_bytes + 128, {**source, 'podcast': podcast}, 'verification_failed', 3),
            ]:
                with self.subTest(name=name), patch.object(runner, 'MAX_BUILD_EXPANDED', maximum):
                    work = root / name
                    work.mkdir()
                    stream.reset_mock()
                    with self.assertRaises(runner.ArchiveError) as caught:
                        runner.build_archive(build_source, work)
                    self.assertEqual(caught.exception.code, error)
                    self.assertEqual(stream.call_count, requests)
                    pack.assert_not_called()

    def test_generated_tree_budget_includes_the_final_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);sample=root/'sample.mp3'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a','libmp3lame',str(sample)],check=True)
            raw={'cardId':'abc12','title':'Example','content':{'chapters':[{'tracks':[{'title':'Track','trackUrl':'https://media.test/opaque'}]}]}}
            public=copy.deepcopy(raw);del public['content']['chapters'][0]['tracks'][0]['trackUrl']
            def download(url,path,**kwargs):Path(path).write_bytes(sample.read_bytes());return 'audio/mpeg'
            first=root/'first';first.mkdir()
            with patch.object(runner,'stream_file',side_effect=download):runner.build_archive({'card':raw,'publicCard':public},first)
            complete_size=sum(p.stat().st_size for p in (first/'Example').rglob('*') if p.is_file())
            second=root/'second';second.mkdir()
            with patch.object(runner,'stream_file',side_effect=download),patch.object(runner,'MAX_BUILD_EXPANDED',complete_size-1):
                with self.assertRaises(runner.ArchiveError) as caught:runner.build_archive({'card':raw,'publicCard':public},second)
            self.assertEqual(caught.exception.code,'resource_limit');self.assertFalse(list(second.glob('*.7z')))

    def test_historical_snapshot_is_labeled_and_verified_without_changing_demo_labels(self):
        from archive_inspector import verify_generated_archive, verify_manifest
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);sample=root/'sample.mp3'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a','libmp3lame',str(sample)],check=True)
            for demo in [False,True]:
                with self.subTest(demo=demo):
                    work=root/str(demo);work.mkdir()
                    raw={'cardId':'abc12','title':'Example','metadata':{'description':'Discover: 1 tracks' if demo else 'Original playlist'},'content':{'chapters':[{'tracks':[{'title':'Track','trackUrl':'https://media.test/private?token=secret'}]}]}}
                    public=copy.deepcopy(raw);del public['content']['chapters'][0]['tracks'][0]['trackUrl']
                    snapshot={'sha256':'a'*64,'label':'2025-01-17','sourceUpdatedAt':'2025-01-17T06:04:40.447Z','playlistDurationSeconds':0.2,'trackCount':1,'privateUrl':'https://private.test/secret'}
                    def download(url,path,**kwargs):Path(path).write_bytes(sample.read_bytes());return 'audio/mpeg'
                    with patch.object(runner,'stream_file',side_effect=download):
                        archive=runner.build_drive_archive({'card':raw,'publicCard':public,'sourceSnapshot':snapshot},work)
                    self.assertIn('[Snapshot 2025-01-17]',archive.name);self.assertEqual('[DEMO]' in archive.name,demo)
                    restored=work/'restored';restored.mkdir();verify_generated_archive(archive,restored)
                    folder=next(restored.iterdir());verify_manifest(folder,required=True)
                    evidence=json.loads((folder/'source-snapshot.json').read_text())
                    self.assertEqual(evidence,{k:v for k,v in snapshot.items() if k!='privateUrl'}|{'kind':'immutable_historical_playlist'})
                    for file in folder.rglob('*'):
                        if file.suffix in {'.json','.txt'}:self.assertNotIn('token=secret',file.read_text())

    def test_generated_archives_use_catalog_preview_descriptions_and_preserve_full_marketing_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);sample=root/'sample.mp3'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a','libmp3lame',str(sample)],check=True)
            for index,(description,demo) in enumerate([('Discover: A preview',True),('Story: Prologue',True),('Discover the science',False)]):
                with self.subTest(description=description):
                    work=root/str(index);work.mkdir()
                    card={'cardId':'abc12','title':'Example','metadata':{'description':description},'content':{'chapters':[{'tracks':[{'title':'Track','trackUrl':'https://media.test/opaque'}]}]}}
                    public=copy.deepcopy(card);del public['content']['chapters'][0]['tracks'][0]['trackUrl']
                    def download(url,path,**kwargs):Path(path).write_bytes(sample.read_bytes());return 'audio/mpeg'
                    with patch.object(runner,'stream_file',side_effect=download):archive=runner.build_archive({'card':card,'publicCard':public},work)
                    self.assertEqual('[DEMO]' in archive.name,demo)

    def test_historical_snapshot_label_cannot_inject_paths(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner,'stream_file') as download:
            card={'cardId':'abc12','title':'Example'}
            with self.assertRaises(runner.ArchiveError) as error:
                runner.build_archive({'card':card,'publicCard':card,'sourceSnapshot':{'sha256':'a'*64,'label':'../../escape'}},Path(tmp))
            self.assertEqual(error.exception.code,'source_unavailable');download.assert_not_called()

    def test_drive_build_releases_unpacked_workspace_before_restore_without_overwriting(self):
        from archive_inspector import safe_extract, verify_manifest
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);sample=root/'sample.mp3'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a','libmp3lame',str(sample)],check=True)
            work=root/'job';work.mkdir();sentinel=work/'retained-input';sentinel.write_bytes(b'keep')
            raw={'cardId':'abc12','title':'Example','content':{'chapters':[{'tracks':[{'title':'Track','trackUrl':'https://media.test/opaque'}]}]}}
            public=copy.deepcopy(raw);del public['content']['chapters'][0]['tracks'][0]['trackUrl']
            def download(url,path,**kwargs):Path(path).write_bytes(sample.read_bytes());return 'audio/mpeg'
            with patch.object(runner,'stream_file',side_effect=download):
                archive=runner.build_drive_archive({'card':raw,'publicCard':public},work)
                self.assertEqual(set(work.iterdir()),{archive,sentinel})
                original=archive.read_bytes()
                with self.assertRaises(FileExistsError):runner.build_drive_archive({'card':raw,'publicCard':public},work)
                self.assertEqual(archive.read_bytes(),original);self.assertEqual(sentinel.read_bytes(),b'keep')
                self.assertEqual(set(work.iterdir()),{archive,sentinel})
            restored=root/'restored';restored.mkdir();safe_extract(archive,restored)
            verify_manifest(restored/'Example',required=True)
            self.assertEqual(len(list(restored.rglob('*.mp3'))),1)

    def test_layout_privacy_tags_and_checksums(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sample = work/'sample.mp3'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a','libmp3lame',str(sample)],check=True)
            raw = {'cardId':'abc12','title':'Example','userId':'yoto','email':'private@example.test',
                   'metadata':{'author':'Published Author','category':'Stories','description':'Discover: 1 track'},
                   'content':{'chapters':[{'tracks':[{'title':'Track','trackUrl':'https://media.example.test/private?token=credential','duration':1,'key':'1'}]}]}}
            public = copy.deepcopy(raw); public.pop('email');public['userId']='yoto'; public['content']['chapters'][0]['tracks'][0]['trackUrl']='redacted'
            def download(url,path,**kwargs):
                Path(path).write_bytes(sample.read_bytes());return 'audio/mpeg'
            supplements=work/'publisher-documents';supplements.mkdir()
            (supplements/'Transcript.pdf').write_bytes(b'%PDF synthetic publisher transcript')
            output=work/'output';output.mkdir()
            with patch.object(runner,'stream_file',side_effect=download):
                archive=runner.build_archive({'card':raw,'publicCard':public,'supplementFolder':str(supplements)},output)
            self.assertIn('[DEMO][abc12]',archive.name)
            extracted=work/'extracted'
            with py7zr.SevenZipFile(archive,'r') as handle:
                self.assertIsNone(handle.testzip())
            with py7zr.SevenZipFile(archive,'r') as handle:
                handle.extractall(extracted)
            folder=extracted/'Example'
            self.assertEqual((folder/'supplements'/'Transcript.pdf').read_bytes(),b'%PDF synthetic publisher transcript')
            self.assertTrue((folder/'card.txt').exists());self.assertTrue((folder/'tracks.txt').exists())
            audio=list((folder/'audio_files').glob('*.mp3'))[0]
            self.assertEqual(str(ID3(audio)['TPE1']),'Published Author')
            self.assertEqual(str(ID3(audio)['TRCK']),'1/1')
            manifest=json.loads((folder/'manifest.json').read_text())
            for name,entry in manifest['files'].items():
                self.assertEqual(hashlib.sha256((folder/name).read_bytes()).hexdigest(),entry['sha256'])
            for path in folder.rglob('*'):
                if path.is_file():
                    self.assertNotIn(b'credential',path.read_bytes());self.assertNotIn(b'private@example.test',path.read_bytes())
    def test_capture_failure_reports_kind_without_private_resource_urls(self):
        for kind in ['image', 'audio']:
            private = 'https://media.example.test/private?token=private-token'
            raw = {'content': {'chapters': [{'tracks': [{'trackUrl': private}]}]}}
            if kind == 'image': raw['metadata'] = {'cover': {'imageL': private}}
            with tempfile.TemporaryDirectory() as tmp, patch.object(runner, 'stream_file', side_effect=runner.ArchiveError('media_access_denied')), patch('builtins.print') as output:
                with self.assertRaises(runner.ArchiveError):
                    runner.capture_space_media({'card': raw}, Path(tmp))
                self.assertEqual(output.call_args.args, ('Archive resource failed: ' + kind,))
                self.assertNotIn('private-token', str(output.call_args_list))

    def test_mixed_m4a_and_native_wav_archive_preserves_pcm_credits_cover_and_privacy(self):
        import wave
        from mutagen.wave import WAVE
        from mutagen.mp4 import MP4
        from mutagen.id3 import TXXX
        from archive_inspector import verify_generated_archive
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);samples={}
            for suffix,codec in [('.m4a','aac'),('.wav','pcm_s16le')]:
                path=root/('sample'+suffix)
                subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a',codec,str(path)],check=True)
                samples[suffix]=path
            original=WAVE(samples['.wav']);original.add_tags();original.tags.add(TXXX(encoding=3,desc='credential',text='private-token'));original.save()
            with wave.open(str(samples['.wav']),'rb') as audio:pcm=audio.readframes(audio.getnframes())
            image=root/'cover.png';runner.Image.new('RGB',(2,2),'blue').save(image)
            raw={'cardId':'abc12','title':'Mixed audio','metadata':{'author':'Published Author','cover':{'imageL':'https://media.test/cover?token=private-token'}},'content':{'chapters':[{'tracks':[{'title':'Opening','trackUrl':'https://media.test/first.m4a?token=private-token'},{'title':'Ending','trackUrl':'https://media.test/last.wav?token=private-token'}]}]}}
            def download(url,path,**kwargs):
                suffix='.m4a' if 'first.m4a' in url else '.wav' if 'last.wav' in url else '.png'
                Path(path).write_bytes((image if suffix=='.png' else samples[suffix]).read_bytes())
                return {'.m4a':'audio/x-m4a','.wav':'audio/wav','.png':'image/png'}[suffix]
            work=root/'job';work.mkdir()
            with patch.object(runner,'stream_file',side_effect=download):archive=runner.build_drive_archive({'card':raw,'publicCard':copy.deepcopy(raw)},work)
            restored=work/'restored';restored.mkdir();verify_generated_archive(archive,restored)
            folder=next(restored.iterdir());wav=next(folder.rglob('*.wav'));m4a=next(folder.rglob('*.m4a'))
            with wave.open(str(wav),'rb') as audio:self.assertEqual(audio.readframes(audio.getnframes()),pcm)
            tags=WAVE(wav).tags;self.assertEqual(str(tags['TIT2']),'Ending');self.assertEqual(str(tags['TPE1']),'Published Author');self.assertEqual(str(tags['TRCK']),'2/2');self.assertTrue(tags.getall('APIC'));self.assertFalse(tags.getall('TXXX'))
            self.assertEqual(MP4(m4a)['\xa9nam'],['Opening']);self.assertEqual(MP4(m4a)['trkn'],[(1,2)])
            for file in folder.rglob('*'):
                if file.is_file():self.assertNotIn(b'private-token',file.read_bytes())

    def test_catalog_build_failure_reports_resource_without_private_details(self):
        private='https://media.test/private?token=private-token'
        for stage,kind in [('cover','cover'),('download','audio'),('tags','audio'),('icon','icon')]:
            raw={'cardId':'abc12','title':'Example','content':{'chapters':[{'tracks':[{'trackUrl':private}]}]}}
            if stage=='cover':raw['metadata']={'cover':{'imageL':private}}
            if stage=='icon':raw['content']['chapters'][0]['tracks'][0]['display']={'icon16x16':private}
            public=copy.deepcopy(raw)
            def download(url,path,**kwargs):
                if stage=='download':raise runner.ArchiveError('media_format_unsupported')
                Path(path).write_bytes(b'audio');return 'audio/mpeg'
            def image(*args):raise ValueError('private-token: '+private)
            with self.subTest(stage=stage),tempfile.TemporaryDirectory() as tmp,patch.object(runner,'stream_file',side_effect=download),patch.object(runner,'normalized_image',side_effect=image),patch.object(runner,'strip_source_tags',side_effect=ValueError(private) if stage=='tags' else None),patch.object(runner,'tag_audio'),patch('builtins.print') as output:
                expected=runner.ArchiveError if stage=='download' else ValueError
                with self.assertRaises(expected):runner.build_archive({'card':raw,'publicCard':public},Path(tmp))
                self.assertEqual(output.call_args_list,[unittest.mock.call('Archive resource failed: '+kind)])
                self.assertNotIn('private-token',str(output.call_args_list))

    def test_worker_held_gofile_token_is_used_in_memory_only(self):
        client = Mock()
        client.headers = {}; client.lost.is_set.return_value = False
        client.call.side_effect = [
            {'leaseToken':'private-lease'},
            {'card':{},'publicCard':{},'gofileToken':'private-gofile-token'},
            {'ok':True}, {'ok':True}
        ]
        with patch.object(runner,'Client',return_value=client), patch.object(runner,'build_archive',return_value=Path('/tmp/synthetic.7z')) as build, patch.object(runner,'upload',return_value={'pageUrl':'https://gofile.io/d/synthetic'}) as upload, patch.object(runner.threading,'Thread'), patch('builtins.print') as output:
            self.assertEqual(runner.main(),0)
            self.assertEqual(upload.call_args.args,(Path('/tmp/synthetic.7z'),'private-gofile-token'))
            self.assertIn('on_uploaded', upload.call_args.kwargs)
            self.assertNotIn('gofileToken', build.call_args.args[0])
            self.assertNotIn('private-gofile-token',str(output.call_args_list))

    def receipt(self, payload=b'verified archive bytes'):
        md5=hashlib.md5(payload).hexdigest()
        return {'filename':'Example.7z','bytes':len(payload),'sha256':hashlib.sha256(payload).hexdigest(),
                'contentId':'file-id','pageUrl':'https://gofile.io/d/example','parentFolder':'folder-id',
                'md5':md5,'providerMd5':md5,'providerBytes':len(payload),'uploadedAt':1234567890000,
                'verification':'upload-receipt'}

    def test_free_receipt_resumes_without_any_provider_request(self):
        receipt=self.receipt()
        with patch.object(runner.requests,'get') as get, patch.object(runner,'stream_file') as download:
            result=runner.verify_upload(receipt,'owner-token')
            self.assertEqual(result,receipt)
            get.assert_not_called();download.assert_not_called()

    def test_receipt_resume_needs_no_source_fetch_or_upload(self):
        client=Mock();client.headers={};client.lost.is_set.return_value=False
        receipt=self.receipt()
        client.call.side_effect=[{'leaseToken':'lease','uploadReceipt':receipt},{'ok':True},{'ok':True}]
        with patch.object(runner,'Client',return_value=client), patch.object(runner.threading,'Thread'), patch.object(runner,'build_archive') as build, patch.object(runner,'upload') as upload:
            self.assertEqual(runner.main(),0)
            self.assertEqual([c.args[0] for c in client.call.call_args_list],['claim','checkpoint','complete'])
            build.assert_not_called();upload.assert_not_called()

    def test_legacy_and_incomplete_receipts_stay_unavailable(self):
        for field in ['md5','providerMd5','providerBytes','uploadedAt','verification']:
            receipt=self.receipt();receipt.pop(field)
            with self.assertRaises(runner.ArchiveError) as error:runner.verify_upload(receipt)
            self.assertEqual(error.exception.code,'verification_unavailable')

    def response(self, status='ok', data=None, http=200):
        response=Mock();response.status_code=http
        response.json.return_value={'status':status,'data':data or {}}
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        return response

    def test_free_upload_matches_receipt_and_never_lists_content(self):
        payload=b'locally verified archive';receipt=self.receipt(payload)
        data={'id':'file-id','parentFolder':'folder-id','downloadPage':receipt['pageUrl'],
              'size':len(payload),'md5':receipt['md5'].upper()}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Example.7z';path.write_bytes(payload)
            saved=[]
            def persist(receipt):saved.append(receipt.copy());return receipt
            with patch.object(runner.requests,'post',return_value=self.response(data=data)) as post, patch.object(runner.requests,'get') as get:
                result=runner.upload(path,'private-owner-token',on_uploaded=persist)
                self.assertEqual(result['verification'],'upload-receipt')
                self.assertEqual(result['providerMd5'],receipt['md5'])
                self.assertEqual(saved[0],result)
                self.assertEqual(post.call_args.args[0],'https://upload.gofile.io/uploadfile')
                self.assertEqual(post.call_args.kwargs['headers']['Authorization'],'Bearer private-owner-token')
                get.assert_not_called()

    def test_mismatched_upload_is_saved_but_cannot_complete(self):
        payload=b'archive'
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Example.7z';path.write_bytes(payload)
            for data in [{'size':len(payload)+1,'md5':hashlib.md5(payload).hexdigest()},
                         {'size':len(payload),'md5':'0'*32}, {'size':len(payload)}]:
                data.update({'id':'file-id','parentFolder':'folder-id','downloadPage':'https://gofile.io/d/example'})
                saved=Mock(side_effect=lambda x:x)
                with patch.object(runner.requests,'post',return_value=self.response(data=data)):
                    with self.assertRaises(runner.ArchiveError):runner.upload(path,'owner-token',on_uploaded=saved)
                saved.assert_called_once()

    def test_upload_transport_failures_are_distinct_and_never_retried_or_exposed(self):
        failures=[(runner.requests.exceptions.ConnectTimeout,'upload_connect_timeout'),
                  (runner.requests.exceptions.ReadTimeout,'upload_response_timeout'),
                  (runner.requests.exceptions.ConnectionError,'upload_connection_failed'),
                  (ValueError,'upload_response_invalid')]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Example.7z';path.write_bytes(b'archive')
            for error,code in failures:
                with self.subTest(code=code),patch.object(runner.requests,'post',side_effect=error('secret-url-and-token')) as post:
                    with self.assertRaises(runner.ArchiveError) as caught:runner.upload(path,'private-owner-token')
                    self.assertEqual(caught.exception.code,code)
                    self.assertNotIn('secret-url-and-token',str(caught.exception))
                    self.assertEqual(post.call_count,1)

    def test_plain_text_rate_limit_is_classified_without_parsing_or_retrying(self):
        response=self.response(http=429);response.json.side_effect=ValueError('private response')
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Example.7z';path.write_bytes(b'archive')
            with patch.object(runner.requests,'post',return_value=response) as post:
                with self.assertRaises(runner.ArchiveError) as caught:runner.upload(path,'private-token')
                self.assertEqual(caught.exception.code,'provider_rate_limited');response.json.assert_not_called();self.assertEqual(post.call_count,1)

    def test_provider_json_errors_are_classified_even_with_http_200(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Example.7z';path.write_bytes(b'archive')
            for status,code in [('error-notPremium','provider_plan_required'),('error-token','upload_auth_required'),
                                ('error-limits','provider_quota_exceeded'),('error-rateLimit','provider_rate_limited')]:
                with patch.object(runner.requests,'post',return_value=self.response(status=status)), patch('builtins.print') as output:
                    with self.assertRaises(runner.ArchiveError) as error:runner.upload(path,'private-owner-token')
                    self.assertEqual(error.exception.code,code)
                    self.assertNotIn('private-owner-token',str(output.call_args_list))

    def test_radio_and_failed_media_never_produce_an_archive(self):
        raw={'cardId':'abc12','title':'Radio','content':{'playbackType':'radio','chapters':[{'tracks':[{'title':'Live','trackUrl':'https://example.test/live'}]}]}}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(runner.ArchiveError):
                runner.build_archive({'card':raw,'publicCard':raw},Path(tmp))
            self.assertEqual(list(Path(tmp).glob('*.7z')),[])
    def test_invalid_network_destinations_are_rejected(self):
        for url in ['http://example.test/a','https://user:pass@example.test/a','https://127.0.0.1/a','https://[::1]/a']:
            with self.assertRaises(runner.ArchiveError):runner.public_url(url)

if __name__=='__main__':unittest.main()

class SpaceVersionTests(unittest.TestCase):
    def test_uses_captured_bytes_and_version_suffix_without_refetching(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sample = work / 'sample.mp3'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a','libmp3lame',str(sample)],check=True)
            image = work / 'image.png';Image.new('RGB',(16,16),'red').save(image)
            raw = {'cardId':'abc12','title':'Versioned','metadata':{'cover':{'imageL':'https://images.test/cover.png'}},'content':{'chapters':[{'tracks':[{'title':'First','type':'audio','trackUrl':'https://media.test/audio.mp3'}]}]}}
            def download(url, path, **kwargs):
                Path(path).write_bytes((image if 'images.test' in url else sample).read_bytes())
                return 'image/png' if 'images.test' in url else 'audio/mpeg'
            with patch.object(runner,'stream_file',side_effect=download):
                captures, hashes = runner.capture_space_media({'card':raw},work)
            self.assertEqual(hashes['audio:0'],runner.digest(sample))
            self.assertEqual(hashes['image:0'],runner.digest(image))
            public = copy.deepcopy(raw);del public['content']['chapters'][0]['tracks'][0]['trackUrl']
            output = work/'out';output.mkdir()
            with patch.object(runner,'stream_file',side_effect=AssertionError('must use frozen bytes')):
                archive = runner.build_archive({'card':raw,'publicCard':public,'playlistVersion':{'number':3}},output,captures)
            self.assertTrue(archive.name.endswith(' (v3).7z'))
            extracted=work/'extracted'
            with py7zr.SevenZipFile(archive,'r') as handle:handle.extractall(extracted)
            self.assertEqual(len(list(extracted.rglob('*.mp3'))),1)
            for file in extracted.rglob('*'):
                if file.is_file() and file.suffix in {'.json','.txt'}:
                    self.assertNotIn('media.test',file.read_text())

class OggArchiveTests(unittest.TestCase):
    def test_binary_mime_artwork_requires_a_complete_supported_image(self):
        import io
        from PIL import Image
        image=io.BytesIO();Image.new('RGB',(16,16),'red').save(image,format='PNG')
        for payload,allowed,expected in [(image.getvalue(),{'image/png'},'image/png'),
                (image.getvalue(),{'image/jpeg'},None),
                (b'<svg xmlns="http://www.w3.org/2000/svg"/>',{'image/png'},None),
                (image.getvalue()[:24],{'image/png'},None)]:
            with self.subTest(allowed=allowed,expected=expected), tempfile.TemporaryDirectory() as tmp:
                response=Mock(status_code=200,is_redirect=False)
                response.headers={'Content-Type':'application/octet-stream','Content-Length':str(len(payload))}
                response.iter_content.return_value=[payload]
                response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
                session=Mock();session.get.return_value=response;session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
                with patch.object(runner,'public_url',side_effect=lambda url:url),patch.object(runner.requests,'Session',return_value=session),patch.object(runner.time,'sleep') as sleep:
                    target=Path(tmp)/'download'
                    if expected:
                        self.assertEqual(runner.stream_file('https://images.test/opaque',target,allowed=allowed,maximum=16*1024**2),expected)
                        self.assertEqual(target.read_bytes(),payload)
                    else:
                        with self.assertRaises(runner.ArchiveError) as error:runner.stream_file('https://images.test/opaque',target,allowed=allowed,maximum=16*1024**2)
                        self.assertEqual(error.exception.code,'media_format_unsupported');self.assertFalse(target.exists());sleep.assert_not_called()

    def test_binary_mime_audio_is_recognized_from_finite_supported_bytes(self):
        for suffix, codec, expected in [('.mp3','libmp3lame','audio/mpeg'),('.m4a','aac','audio/mp4'),
                                      ('.aac','aac','audio/aac'),('.ogg','libopus','audio/ogg'),('.wav','pcm_s16le','audio/wav')]:
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                sample=Path(tmp)/('sample'+suffix)
                subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-c:a',codec,str(sample)],check=True)
                payload=sample.read_bytes();response=Mock(status_code=200,is_redirect=False)
                response.headers={'Content-Type':'application/octet-stream','Content-Length':str(len(payload))}
                response.iter_content.return_value=[payload]
                response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
                session=Mock();session.get.return_value=response;session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
                with patch.object(runner,'public_url',side_effect=lambda url:url),patch.object(runner.requests,'Session',return_value=session):
                    target=Path(tmp)/'download'
                    self.assertEqual(runner.stream_file('https://media.test/opaque',target,allowed=set(runner.AUDIO_FORMATS)),expected)
                    self.assertEqual(target.read_bytes(),payload)

    def test_binary_mime_does_not_admit_html_images_or_live_streams(self):
        for payload,allowed,extra,code in [(b'<html>not audio</html>',set(runner.AUDIO_FORMATS),{},'media_format_unsupported'),
                (b'not an image',{'image/png'},{},'media_format_unsupported'),
                (b'unbounded stream',set(runner.AUDIO_FORMATS),{'icy-name':'Radio'},'media_live_unsupported')]:
            with self.subTest(code=code,allowed=allowed), tempfile.TemporaryDirectory() as tmp:
                response=Mock(status_code=200,is_redirect=False)
                response.headers={'Content-Type':'application/octet-stream',**extra};response.iter_content.return_value=[payload]
                response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
                session=Mock();session.get.return_value=response;session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
                with patch.object(runner,'public_url',side_effect=lambda url:url),patch.object(runner.requests,'Session',return_value=session),patch.object(runner.time,'sleep') as sleep:
                    target=Path(tmp)/'download'
                    with self.assertRaises(runner.ArchiveError) as error:runner.stream_file('https://media.test/opaque',target,allowed=allowed)
                    self.assertEqual(error.exception.code,code);self.assertFalse(target.exists());sleep.assert_not_called()

    def test_finite_podcast_streams_keep_audio_order_tags_cover_and_restore_support(self):
        import base64
        from mutagen import File as AudioFile
        from mutagen.flac import Picture
        from PIL import Image
        from archive_inspector import sanitize_archive
        for codec in ['vorbis', 'libopus']:
            with self.subTest(codec=codec), tempfile.TemporaryDirectory() as tmp:
                work=Path(tmp);sample=work/'sample.ogg'
                subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.2','-metadata','comment=https://private.test/play?token=secret','-ac','2','-c:a',codec,'-strict','-2',str(sample)],check=True)
                image=work/'cover.png';Image.new('RGB',(16,16),'red').save(image)
                raw={'cardId':'ogg12','title':'Ogg playlist','metadata':{'author':'Published Author','cover':{'imageL':'https://images.test/cover.png'}},'content':{'chapters':[{'tracks':[{'title':'First','type':'stream','trackUrl':'https://private.test/first?token=secret'},{'title':'Second','type':'stream','trackUrl':'https://private.test/second?token=secret'}]}]}}
                public=copy.deepcopy(raw)
                for track in public['content']['chapters'][0]['tracks']:del track['trackUrl']
                def download(url,path,**kwargs):
                    is_image='images.test' in url
                    Path(path).write_bytes((image if is_image else sample).read_bytes())
                    return 'image/png' if is_image else 'audio/ogg'
                with patch.object(runner,'stream_file',side_effect=download):
                    captures,hashes=runner.capture_space_media({'card':raw},work)
                self.assertEqual(hashes['audio:0'],runner.digest(sample))
                output=work/'output';output.mkdir()
                archive=runner.build_archive({'card':raw,'publicCard':public},output,captures)
                extracted=work/'extracted'
                with py7zr.SevenZipFile(archive,'r') as handle:handle.extractall(extracted)
                tracks=sorted(extracted.rglob('*.ogg'));self.assertEqual(len(tracks),2)
                for number,path in enumerate(tracks,1):
                    audio=AudioFile(path);self.assertEqual(audio['tracknumber'],[str(number)])
                    self.assertEqual(audio['artist'],['Published Author']);self.assertNotIn('comment',audio)
                    self.assertGreater(audio.info.length,0)
                    cover=Picture(base64.b64decode(audio['metadata_block_picture'][0]));self.assertEqual(cover.data,runner.cover_png(next(extracted.rglob('cover.png'))));self.assertEqual(next(extracted.rglob('cover.png')).read_bytes(),image.read_bytes())
                    self.assertNotIn(b'token=secret',path.read_bytes())
                inspect=work/'inspection';inspect.mkdir()
                result=sanitize_archive(archive,inspect)
                self.assertEqual(result['tracks'],2)

    def test_denied_missing_and_unsupported_media_are_safe_terminal_diagnostics(self):
        for status,mime,expected in [(403,'text/html','media_access_denied'),(404,'text/html','media_unavailable'),(200,'text/html','media_format_unsupported')]:
            with self.subTest(status=status,mime=mime), tempfile.TemporaryDirectory() as tmp:
                response=Mock();response.status_code=status;response.is_redirect=False
                response.headers={'Content-Type':mime};response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
                session=Mock();session.get.return_value=response;session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
                with patch.object(runner,'public_url',side_effect=lambda url:url),patch.object(runner.requests,'Session',return_value=session),patch.object(runner.time,'sleep') as sleep:
                    with self.assertRaises(runner.ArchiveError) as error:runner.stream_file('https://private.test/source?token=secret',Path(tmp)/'partial',allowed=set(runner.AUDIO_FORMATS))
                    self.assertEqual(error.exception.code,expected);self.assertNotIn('secret',str(error.exception))
                    self.assertEqual(session.get.call_count,1);sleep.assert_not_called()
                    self.assertFalse((Path(tmp)/'partial').exists())


class ArchiveEntrypointTests(unittest.TestCase):
    def test_script_entrypoint_preserves_imported_helper_failure_codes(self):
        from archive_inspector import ArchiveError as HelperError
        for code in ('resource_limit', 'unsafe_archive', 'verification_failed'):
            with self.subTest(code=code):
                namespace=runpy.run_path(runner.__file__,run_name='archive_script_fixture')
                self.assertIs(namespace['ArchiveError'],HelperError)
                client=Mock();client.headers={};client.heartbeats=Mock()
                def call(action,value=None):
                    if action=='claim':return {'leaseToken':'synthetic-private-lease'}
                    if action=='source':return {'storageMode':'drive','driveToken':'synthetic-private-token','driveFolder':'synthetic-folder'}
                    return {}
                client.call.side_effect=call
                output=io.StringIO()
                with patch.dict(namespace['main'].__globals__,{'Client':lambda:client,'build_archive':Mock(side_effect=HelperError(code))}),redirect_stdout(output):
                    self.assertEqual(namespace['main'](),1)
                client.call.assert_any_call('fail',{'code':code})
                self.assertIn('Archive job failed: '+code,output.getvalue())
                self.assertNotIn('synthetic-private',output.getvalue())


class ArchiveHttpClientTests(unittest.TestCase):
    def test_accepts_long_public_podcast_redirect_chain(self):
        redirects=[]
        for index in range(5):
            response=Mock();response.is_redirect=True;response.headers={'Location':f'https://tracking{index}.test/episode'}
            response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False);redirects.append(response)
        audio=Mock();audio.is_redirect=False;audio.status_code=200
        audio.headers={'Content-Type':'audio/mpeg','Content-Length':'5'};audio.iter_content.return_value=[b'audio']
        audio.__enter__=Mock(return_value=audio);audio.__exit__=Mock(return_value=False)
        session=Mock();session.get.side_effect=[*redirects,audio]
        session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
        with tempfile.TemporaryDirectory() as tmp,patch.object(runner.requests,'Session',return_value=session),patch.object(runner,'public_url',side_effect=lambda url:url) as validated:
            path=Path(tmp)/'audio'
            runner.stream_file('https://podcast.test/episode',path,allowed=set(runner.AUDIO_FORMATS))
            self.assertEqual(path.read_bytes(),b'audio')
            self.assertEqual(session.get.call_count,6);self.assertEqual(validated.call_count,6)

    def test_redirect_loop_remains_bounded_and_removes_partial_file(self):
        response=Mock();response.is_redirect=True;response.headers={'Location':'https://podcast.test/loop?private=value'}
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        session=Mock();session.get.return_value=response
        session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
        with tempfile.TemporaryDirectory() as tmp,patch.object(runner.requests,'Session',return_value=session),patch.object(runner,'public_url',side_effect=lambda url:url):
            path=Path(tmp)/'audio';path.write_bytes(b'partial')
            with self.assertRaises(runner.ArchiveError) as error:runner.stream_file('https://podcast.test/start',path,attempts=1)
            self.assertEqual(error.exception.code,'media_failed');self.assertNotIn('private',str(error.exception))
            self.assertEqual(session.get.call_count,runner.MAX_MEDIA_REDIRECTS+1);self.assertFalse(path.exists())

    def test_longer_redirect_allowance_still_rejects_private_destination(self):
        response=Mock();response.is_redirect=True;response.headers={'Location':'https://127.0.0.1/private'}
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        session=Mock();session.get.return_value=response
        session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
        def addresses(host,*args,**kwargs):
            return [(runner.socket.AF_INET,runner.socket.SOCK_STREAM,6,'',('127.0.0.1' if host=='127.0.0.1' else '93.184.216.34',443))]
        with tempfile.TemporaryDirectory() as tmp,patch.object(runner.requests,'Session',return_value=session),patch.object(runner.socket,'getaddrinfo',side_effect=addresses):
            with self.assertRaises(runner.ArchiveError):runner.stream_file('https://podcast.test/start',Path(tmp)/'audio',attempts=1)
            self.assertEqual(session.get.call_count,1)

    def test_identifies_itself_on_each_validated_public_redirect_without_credentials(self):
        redirect=Mock();redirect.is_redirect=True;redirect.headers={'Location':'https://media.test/episode.mp3'}
        redirect.__enter__=Mock(return_value=redirect);redirect.__exit__=Mock(return_value=False)
        response=Mock();response.is_redirect=False;response.status_code=200
        response.headers={'Content-Type':'audio/mpeg','Content-Length':'5'};response.iter_content.return_value=[b'audio']
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        session=Mock();session.get.side_effect=[redirect,response]
        session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False)
        with tempfile.TemporaryDirectory() as tmp,patch.object(runner.requests,'Session',return_value=session),patch.object(runner,'public_url',side_effect=lambda url:url) as validated:
            path=Path(tmp)/'episode.mp3'
            self.assertEqual(runner.stream_file('https://podcast.test/episode',path,allowed=set(runner.AUDIO_FORMATS)),'audio/mpeg')
            self.assertEqual(path.read_bytes(),b'audio')
            self.assertEqual(validated.call_count,2)
            self.assertFalse(session.trust_env)
            for call in session.get.call_args_list:
                self.assertEqual(call.kwargs['headers']['User-Agent'],runner.ARCHIVE_USER_AGENT)
                self.assertEqual(call.kwargs['headers']['Accept-Encoding'],'identity')
                self.assertNotIn('Authorization',call.kwargs['headers'])
                self.assertFalse(call.kwargs['allow_redirects'])


class HeartbeatRetryTests(unittest.TestCase):
    def client(self):
        client=object.__new__(runner.Client);client.base='https://ui.yackorder.org/synthetic';client.headers={}
        client.stopped=Mock();client.stopped.wait.return_value=False;client.lost=runner.threading.Event()
        client.stage='packaging';return client

    def response(self,status):
        response=Mock(status_code=status);response.json.return_value={'ok':True}
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        return response

    def test_transient_server_failure_does_not_end_heartbeats(self):
        client=self.client();client.stopped.wait.side_effect=[False,False,True]
        with patch.object(runner.requests,'post',side_effect=[self.response(503),self.response(200)]) as post:
            client.heartbeats()
        self.assertFalse(client.lost.is_set());self.assertEqual(post.call_count,2)
        self.assertEqual([call.args[0] for call in client.stopped.wait.call_args_list],[60,10,60])
        self.assertEqual(post.call_args.kwargs['timeout'],(10,30))

    def test_timeout_and_rate_limit_can_recover_with_bounded_backoff(self):
        client=self.client()
        with patch.object(runner.requests,'post',side_effect=[runner.requests.Timeout(),self.response(429),self.response(200)]) as post:
            self.assertEqual(client.call('heartbeat'),{'ok':True})
        self.assertEqual(post.call_count,3);self.assertEqual([call.args[0] for call in client.stopped.wait.call_args_list],[10,20])

    def test_transient_errors_exhaust_after_three_requests(self):
        client=self.client()
        with patch.object(runner.requests,'post',side_effect=[self.response(500) for _ in range(3)]) as post:
            with self.assertRaises(runner.ArchiveError):client.call('heartbeat')
        self.assertEqual(post.call_count,3)

    def test_permanent_auth_or_lease_rejection_is_never_retried(self):
        for status in [401,403,409,410]:
            with self.subTest(status=status):
                client=self.client()
                with patch.object(runner.requests,'post',return_value=self.response(status)) as post:
                    with self.assertRaises(runner.ArchiveError):client.call('heartbeat')
                self.assertEqual(post.call_count,1);client.stopped.wait.assert_not_called()

    def test_stop_interrupts_transient_backoff(self):
        client=self.client();client.stopped.wait.return_value=True
        with patch.object(runner.requests,'post',return_value=self.response(503)) as post:
            with self.assertRaises(runner.ArchiveError):client.call('heartbeat')
        self.assertEqual(post.call_count,1)

    def test_other_actions_keep_their_existing_failure_policy(self):
        client=self.client()
        with patch.object(runner.requests,'post',return_value=self.response(503)) as post:
            with self.assertRaises(runner.ArchiveError):client.call('source')
        self.assertEqual(post.call_count,1);self.assertEqual(post.call_args.kwargs['timeout'],(10,120))

    def test_pause_retains_server_renewal_behavior(self):
        client=self.client()
        with patch.object(runner.requests,'post',side_effect=[self.response(423),self.response(200)]):
            self.assertEqual(client.call('heartbeat'),{'ok':True})
        client.stopped.wait.assert_called_once_with(10)
