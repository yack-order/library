"""Offline tests for public storage completion events."""
import hashlib
import json
import unittest
from unittest.mock import Mock, call, patch

import storage_runner as storage


class StorageLoggingTests(unittest.TestCase):
    def setUp(self):
        payload = b'archive bytes'
        self.source = {
            'kind': 'delivery', 'checkpoint': {}, 'hot': {'pageUrl': 'https://private.test/file'},
            'runtimeToken': 'private-runtime', 'gofileToken': 'private-token',
            'destinationFolder': 'private-folder',
            'object': {'filename': 'private.7z', 'drive_file_id': 'private-id',
                       'drive_version': '1', 'bytes': len(payload),
                       'sha256': hashlib.sha256(payload).hexdigest()},
        }
        self.client = Mock(headers={})
        self.client.call.side_effect = self.respond
        self.enterContext(patch.object(storage, 'StorageClient', return_value=self.client))
        self.enterContext(patch.object(storage.threading, 'Thread'))
        self.clock = self.enterContext(patch.object(storage, 'time'))
        self.printed = self.enterContext(patch.object(storage, 'print'))
        self.check = self.enterContext(patch.object(storage, 'check_page', return_value='present'))
        self.drive = self.enterContext(patch.object(storage, 'Drive'))
        self.upload = self.enterContext(patch.object(storage, 'upload'))

        def download(file_id, path, **kwargs):
            path.write_bytes(payload)
            return {'parents': ['private-folder']}

        self.drive.return_value.download.side_effect = download
        self.upload.side_effect = lambda path, token, on_uploaded: on_uploaded({'id': 'private-receipt'})

    def respond(self, action, data=None):
        if action == 'claim':
            return {'leaseToken': 'private-lease'}
        if action == 'source':
            return self.source
        return {}

    def run_job(self, expected=0):
        self.printed.reset_mock()
        self.clock.monotonic.side_effect = [10.0, 12.3751]
        self.assertEqual(storage.run_one(), expected)
        self.client.stopped.set.assert_called_with()
        if expected:
            self.assertNotIn('_completed', str(self.printed.call_args_list))
            self.assertNotIn('Storage job completed', str(self.printed.call_args_list))
            return
        legacy, event = self.printed.call_args_list
        self.assertEqual(legacy, call('Storage job completed'))
        self.assertEqual(event.kwargs, {'flush': True})
        self.assertNotIn('private', str(event))
        return json.loads(event.args[0])

    def assert_delivery(self, presence, *, check=False, resumed=False, restored=False):
        self.assertEqual(self.run_job(), {
            'event': 'archive.delivery_completed', 'presence': presence,
            'check_only': check, 'resumed_receipt': resumed,
            'restored': restored, 'wall_seconds': 2.375,
        })
        if not restored:
            self.drive.assert_not_called()
            self.upload.assert_not_called()

    def test_existing_file(self):
        self.assert_delivery('present')
        self.client.call.assert_called_with('complete', {'presence': 'present'})

    def test_check_only_never_claims_an_upload(self):
        self.source.update(checkOnly='private-truthy-value', checkpoint={'hotReceipt': {'private': 1}})
        for result in ('present', 'missing'):
            with self.subTest(result=result):
                self.check.return_value = result
                self.assert_delivery(result, check=True)

    def test_no_page_is_distinct_from_observed_missing(self):
        self.source.update(hot=None, checkOnly=True)
        self.assert_delivery(None, check=True)
        self.source['checkOnly'] = False
        self.assert_delivery(None, restored=True)
        self.check.assert_not_called()
        self.client.call.assert_called_with('complete', {'presence': 'missing'})

    def test_fresh_upload_preserves_original_check_and_protocol(self):
        for result in ('missing', 'unknown'):
            with self.subTest(result=result):
                self.check.return_value = result
                self.source['restoreUnknown'] = result == 'unknown'
                self.client.call.reset_mock()
                self.assert_delivery(result, restored=True)
                self.assertEqual(self.client.call.call_args_list, [
                    call('claim'), call('source'), call('page-result', {'presence': result}),
                    call('upload-intent', {}), call('hot-receipt', {'id': 'private-receipt'}),
                    call('complete', {'presence': 'missing'}),
                ])

    def test_resumed_receipts_do_not_count_as_new_uploads(self):
        self.source['checkpoint']['hotReceipt'] = {'id': 'private-receipt'}
        with patch.object(storage, 'verify_upload') as verify:
            verify.return_value = {'verification': 'upload-receipt'}
            self.assert_delivery(None, resumed=True)
            self.check.assert_not_called()
            verify.return_value = {'verification': 'provider-metadata', 'pageUrl': 'private-page'}
            self.assert_delivery('present', resumed=True)
            self.check.assert_called_once_with('private-page', 'private.7z')
            self.check.return_value = 'missing'
            self.run_job(1)
            self.client.call.assert_called_with('fail', {'code': 'verification_failed'})

    def test_unknown_without_permission_and_uncertain_upload_do_not_log_success(self):
        self.check.return_value = 'unknown'
        self.run_job(1)
        self.client.call.assert_called_with('fail', {'code': 'page_unknown'})
        self.source['checkpoint']['uploadStarted'] = True
        self.run_job(1)
        self.client.call.assert_called_with('fail', {'code': 'upload_uncertain'})

    def test_rejection_during_or_after_upload_never_logs_success(self):
        self.check.return_value = 'missing'
        for rejected in ('hot-receipt', 'complete'):
            def respond(action, data=None):
                if action == rejected:
                    raise storage.ArchiveError('source_unavailable')
                return self.respond(action, data)

            with self.subTest(rejected=rejected):
                self.client.call.side_effect = respond
                self.run_job(1)
                self.client.call.assert_called_with('fail', {'code': 'source_unavailable'})

    def test_failed_cleanup_never_logs_success(self):
        with (patch.object(storage.tempfile, 'TemporaryDirectory') as temp,
              patch.object(storage, 'report_unexpected_failure') as report):
            temp.return_value.__exit__.side_effect = OSError('private-path')
            self.run_job(1)
        report.assert_called_once()
        self.client.call.assert_any_call('complete', {'presence': 'present'})

    def test_log_io_error_does_not_fail_a_completed_job(self):
        self.clock.monotonic.return_value = 1.0
        for writes in ([OSError()], [None, BrokenPipeError()]):
            with self.subTest(writes=len(writes)):
                self.printed.reset_mock()
                self.printed.side_effect = writes
                self.assertEqual(storage.run_one(), 0)
                self.assertEqual(self.printed.call_count, len(writes))
                self.client.call.assert_called_with('complete', {'presence': 'present'})
                self.client.stopped.set.assert_called_with()

    def test_logging_error_does_not_fail_an_accepted_job(self):
        self.clock.monotonic.return_value = 1.0
        for problem in (patch.object(storage, 'deliver', return_value=None),
                        patch.object(storage.json, 'dumps', side_effect=TypeError('private'))):
            with self.subTest(problem=problem.attribute), problem:
                self.printed.reset_mock()
                self.assertEqual(storage.run_one(), 0)
                self.printed.assert_called_once_with('Storage job completed')
                self.assertNotIn('fail', [c.args[0] for c in self.client.call.call_args_list])
                self.client.stopped.set.assert_called_with()

    def test_failed_claim_has_no_success_event_or_failure_callback(self):
        self.client.call.side_effect = storage.ArchiveError('source_unavailable')
        self.run_job(1)
        self.client.call.assert_called_once_with('claim')

    def test_unexpected_labels_are_never_logged(self):
        self.source['checkOnly'] = True
        self.check.return_value = 'private-page-data'
        self.assert_delivery(None, check=True)
        self.source['kind'] = 'private-job-kind'
        self.run_job(1)
        self.assertNotIn('private', str(self.printed.call_args_list))

    def test_other_storage_kinds_only_report_kind_and_elapsed_time(self):
        self.source.update(readToken='private-read', sourceFolder='private-source')
        self.source['checkpoint'] = {
            'cursor': {'queue': [], 'parent': None},
            'coldReceipt': {'id': 'private-receipt'}, 'writeProbeVerified': True,
        }
        for kind in ('inventory', 'inspect', 'import', 'handover'):
            with self.subTest(kind=kind):
                self.source['kind'] = kind
                self.assertEqual(self.run_job(), {
                    'event': 'archive.storage_completed', 'kind': kind, 'wall_seconds': 2.375,
                })
                self.client.call.assert_called_with('complete', {})

    def test_interactive_inspection_logs_only_after_result_is_accepted(self):
        self.source.update(kind='interactive-backfill', mode='inspect', folder='private-folder')
        self.source['object']['card_id'] = 'private-card'
        with patch('interactive_backfill.run_repack', return_value={'detail': 'private-result'}):
            self.assertEqual(self.run_job(), {
                'event': 'archive.storage_completed', 'kind': 'interactive-backfill',
                'wall_seconds': 2.375,
            })
        self.client.call.assert_called_with('interactive-result', {'finding': {'detail': 'private-result'}})
