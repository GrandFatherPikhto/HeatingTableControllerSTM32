"""Explicit GUI start: frozen RAM drafts, autonomous execution and cancellation."""
import copy
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from contextlib import ExitStack
from pathlib import Path
import unittest
from unittest.mock import patch

import controller_link as link
from profile_io import load_profile

try:
    from PyQt6.QtWidgets import QApplication
    from gui.config import OvenConfig
    from gui.main_window import MainWindow
    from gui.link_worker import LinkWorker, JobStream, LinkInterrupted, QUEUE_LIMIT
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


def example():
    return load_profile(Path(__file__).resolve().parents[1] / 'profiles/aluminium-disk-447g-programs.toml')


class StartClientTests(unittest.TestCase):
    def simulate(self, *, loaded=True, lost_ack=False, no_status=False, cancel=False, busy=False):
        profile = example()
        expected = link.bundle_crc(profile)
        state = {'revision': 2, 'active_hash': expected, 'saved_hash': expected}
        stopped = {'running': 0, 'fault': 0, 'lcd_ok': 1, 'selected': 1}
        running = {**stopped, 'running': 1, 'run_session': 1, 'mode': 0}
        bundle = {'state': dict(state), 'programs': link.wire_programs(profile['programs']),
                  'selected_program': 1, 'models': {}, 'channels': profile['channels']}
        calls = []
        class Stream:
            interrupted = False
        stream = Stream()

        def exchange(_stream, operation, values=(), **kwargs):
            calls.append((operation, values))
            if operation == 'ARM':
                if cancel:
                    stream.interrupted = True
                return [7, state['revision'], expected, 0]
            if operation == 'START':
                if lost_ack:
                    raise TimeoutError('lost ACK')
                return None
            raise AssertionError(operation)

        with ExitStack() as stack:
            stack.enter_context(patch.object(link, 'info', return_value={'protocol': 3, 'schema': 3, 'features': 255}))
            states = [dict(state, active_hash=expected if loaded else 0), dict(state)]
            stack.enter_context(patch.object(link, 'config_state', side_effect=states))
            statuses = [dict(stopped, running=int(busy)), TimeoutError('state lost') if no_status else running]
            stack.enter_context(patch.object(link, 'status', side_effect=statuses))
            stack.enter_context(patch.object(link, 'select_program', return_value={'state': state, 'status': stopped}))
            stack.enter_context(patch.object(link, 'read_bundle', return_value=bundle))
            upload = stack.enter_context(patch.object(link, 'upload_bundle', return_value={}))
            stack.enter_context(patch.object(link, 'exchange', side_effect=exchange))
            if busy or cancel:
                with self.assertRaises(RuntimeError):
                    link.start_program(stream, profile, 'Photores80')
                self.assertNotIn('START', [op for op, _ in calls])
                return
            if no_status:
                with self.assertRaises(link.LinkResultUnknown):
                    link.start_program(stream, profile, 'Photores80')
            else:
                result = link.start_program(stream, profile, 'Photores80')
                self.assertEqual(result['status']['running'], 1)
                self.assertEqual(result['uploaded'], not loaded)
                self.assertEqual(result['ack'], not lost_ack)
                self.assertEqual(result['reconciled'], lost_ack)
            self.assertEqual([op for op, _ in calls], ['ARM', 'START'])
            self.assertEqual(calls[1][1], [7, 1, 0, 0])
            if loaded:
                upload.assert_not_called()
            else:
                self.assertEqual(upload.call_args.kwargs['mode'], 'apply')

    def test_loaded_bundle_starts_once_autonomously(self):
        self.simulate()

    def test_changed_bundle_is_applied_in_ram(self):
        self.simulate(loaded=False)

    def test_busy_refuses_without_upload_or_start(self):
        self.simulate(busy=True)

    def test_lost_start_ack_is_reconciled_without_retry(self):
        self.simulate(lost_ack=True)

    def test_unknown_start_is_not_retried(self):
        self.simulate(lost_ack=True, no_status=True)

    def test_stop_after_arm_prevents_start(self):
        self.simulate(cancel=True)

    def test_select_refuses_hash_changed_since_slot_was_chosen(self):
        with patch.object(link, 'info', return_value={'protocol': 3, 'schema': 3, 'features': 255}), \
                patch.object(link, 'status', return_value={'running': 0, 'fault': 0, 'lcd_ok': 1}), \
                patch.object(link, 'config_state', return_value={'revision': 2, 'active_hash': 222}), \
                patch.object(link, 'exchange') as exchange:
            with self.assertRaisesRegex(RuntimeError, 'STALE'):
                link.select_program(None, 1, expected_hash=111)
            exchange.assert_not_called()


@unittest.skipUnless(HAVE_QT, 'Requires Qt')
class StartGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_queued_start_uses_frozen_profile_and_refuses_double_click(self):
        config = OvenConfig.load(Path(__file__).resolve().parents[1] / 'profiles/aluminium-disk-447g-programs.toml')
        config.path = None
        window = MainWindow(config)
        window.link = object()
        window._device_ready = True
        window.editor.select_program(config.programs[0])
        queued = []
        def submit(name, function, **kwargs):
            queued.append((name, function))
            return 1
        try:
            with patch.object(window, '_submit', side_effect=submit):
                window.start_controller()
                window.start_controller()
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0][0], 'start')
            self.assertTrue(window._start_pending)
            config.programs[0].steps[0].target_c = 70
            class Stream:
                class worker:
                    caps = {'protocol': 3, 'schema': 3, 'features': 255}
            with patch.object(link, 'start_program') as start:
                queued[0][1](Stream())
                frozen = start.call_args.args[1]
                self.assertEqual(frozen['programs'][0]['steps'][0]['target_c'], 80)
                self.assertEqual(start.call_args.args[2], 'Photores80')
            expected = link.bundle_crc(frozen)
            result = {'program_name': 'Photores80', 'hash': expected,
                      'state': {'revision': 3, 'active_hash': expected},
                      'status': {'running': 1, 'selected': 1, 'stage': 1, 'phase': 1},
                      'session': 1, 'ack': True, 'uploaded': True, 'caps': {},
                      'bundle': {**copy.deepcopy(frozen), 'models': {},
                                 'state': {'revision': 3, 'active_hash': expected}}}
            window._on_job_done(1, 'start', result)
            self.assertFalse(window._start_pending)
            self.assertTrue(window._draft_dirty)
            self.assertFalse(window.start_action.isEnabled())
            self.assertIn('Запущена', window.status_mode.text())
        finally:
            window.link = None
            window._exported_rows = len(window.session)
            window.close()

    def test_restore_invalidates_payload_until_actual_bundle_is_read(self):
        window = MainWindow(OvenConfig.default())
        try:
            window.device_state = {'revision': 2, 'active_hash': 222}
            window._set_active_bundle({'state': dict(window.device_state), 'programs': []})
            with patch.object(window, '_submit') as submit:
                window._on_job_done(1, 'crestore', {'revision': 3, 'active_hash': 111})
            self.assertFalse(window._active_ready())
            self.assertFalse(window._device_ready)
            self.assertEqual(submit.call_args.args[0], 'sync')
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_stop_cancels_all_queued_starts_even_if_queue_is_full(self):
        worker = LinkWorker('unused', 115200)
        for _ in range(QUEUE_LIMIT):
            worker.submit('start', lambda stream: self.fail('cancelled start executed'))
        worker.submit('stop', lambda stream: None, priority=True)
        self.assertEqual([job[1] for job in worker._jobs], ['stop'])
        worker.interrupted = True
        with self.assertRaises(LinkInterrupted):
            JobStream(worker).write(b'HT1 START stale\r\n')


if __name__ == '__main__':
    unittest.main()
