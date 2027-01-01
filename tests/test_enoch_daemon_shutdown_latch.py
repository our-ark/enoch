"""A native daemon must stop even if a helper consumed the signal exception."""
from unittest import TestCase
from unittest.mock import MagicMock, patch
import signal

from enoch.app import core, restarts
from enoch.app.models import ShutdownRequested


class UnexpectedPoll(BaseException):
    pass


class DaemonShutdownLatchTests(TestCase):
    def setUp(self):
        restarts.SHUTDOWN_SIGNALLED.clear()
        self.addCleanup(restarts.SHUTDOWN_SIGNALLED.clear)

    def test_swallowed_signal_exception_stops_before_next_poll(self):
        app = MagicMock()
        handlers = {}
        with patch.object(core.signal, "signal", side_effect=lambda sig, fn: handlers.__setitem__(sig, fn)):
            core._install_shutdown_handlers()

        def poll():
            if app.run_once.call_count > 1:
                raise UnexpectedPoll("Unexpected second poll after shutdown")
            # Model a helper's broad exception handler consuming a signal raised
            # during a native polling operation, leaving the durable process latch.
            try:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            except RuntimeError:
                pass

        app.run_once.side_effect = poll
        with self.assertRaises(ShutdownRequested):
            core.EnochApplication.run_forever(app)
        app.run_once.assert_called_once()
        app.quota_warnings.stop.assert_called_once()
        app.runtime_access.stop.assert_called_once()
        app._stop_cron_scheduler.assert_called_once()

    def test_latched_signal_at_loop_entry_never_polls(self):
        app = MagicMock()
        restarts.SHUTDOWN_SIGNALLED.set()
        app.run_once.side_effect = UnexpectedPoll("Should not poll")
        with self.assertRaises(ShutdownRequested):
            core.EnochApplication.run_forever(app)
        app.run_once.assert_not_called()
