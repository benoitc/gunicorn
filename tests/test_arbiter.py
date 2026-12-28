#
# This file is part of gunicorn released under the MIT license.
# See the NOTICE for more information.

import os
import signal
import logging
from unittest import mock

import pytest

import gunicorn.app.base
import gunicorn.arbiter
import gunicorn.errors
from gunicorn.config import ReusePort


class DummyApplication(gunicorn.app.base.BaseApplication):
    """
    Dummy application that has a default configuration.
    """

    def init(self, parser, opts, args):
        """No-op"""

    def load(self):
        """No-op"""

    def load_config(self):
        """No-op"""


class ReloadableConfigApplication(DummyApplication):
    """
    Application applying `settings_override` on every (re)load, so tests can
    change the configuration between reloads like an edited config file.
    """
    settings_override = {}

    def load_config(self):
        for key, value in self.settings_override.items():
            self.cfg.set(key, value)


@mock.patch('gunicorn.sock.close_sockets')
def test_arbiter_stop_closes_listeners(close_sockets):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    listener1 = mock.Mock()
    listener2 = mock.Mock()
    listeners = [listener1, listener2]
    arbiter.LISTENERS = listeners
    arbiter.stop()
    close_sockets.assert_called_with(listeners, True)


@mock.patch('gunicorn.sock.close_sockets')
def test_arbiter_stop_child_does_not_unlink_listeners(close_sockets):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.reexec_pid = os.getpid()
    arbiter.stop()
    close_sockets.assert_called_with([], False)


@mock.patch('gunicorn.sock.close_sockets')
def test_arbiter_stop_parent_does_not_unlink_listeners(close_sockets):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.master_pid = os.getppid()
    arbiter.stop()
    close_sockets.assert_called_with([], False)


@mock.patch('gunicorn.sock.close_sockets')
def test_arbiter_stop_does_not_unlink_systemd_listeners(close_sockets):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.systemd = True
    arbiter.stop()
    close_sockets.assert_called_with([], False)


@mock.patch('gunicorn.sock.close_sockets')
def test_arbiter_stop_does_not_unlink_when_using_reuse_port(close_sockets):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.cfg.settings['reuse_port'] = ReusePort()
    arbiter.cfg.settings['reuse_port'].set(True)
    arbiter.stop()
    close_sockets.assert_called_with([], False)


@mock.patch('os.getpid')
@mock.patch('os.fork')
@mock.patch('os.execvpe')
def test_arbiter_reexec_passing_systemd_sockets(execvpe, fork, getpid):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.LISTENERS = [mock.Mock(), mock.Mock()]
    arbiter.systemd = True
    fork.return_value = 0
    getpid.side_effect = [2, 3]
    arbiter.reexec()
    environ = execvpe.call_args[0][2]
    assert environ['GUNICORN_PID'] == '2'
    assert environ['LISTEN_FDS'] == '2'
    assert environ['LISTEN_PID'] == '3'


@mock.patch('os.getpid')
@mock.patch('os.fork')
@mock.patch('os.execvpe')
def test_arbiter_reexec_passing_gunicorn_sockets(execvpe, fork, getpid):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    listener1 = mock.Mock()
    listener2 = mock.Mock()
    listener1.fileno.return_value = 4
    listener2.fileno.return_value = 5
    arbiter.LISTENERS = [listener1, listener2]
    fork.return_value = 0
    getpid.side_effect = [2, 3]
    arbiter.reexec()
    environ = execvpe.call_args[0][2]
    assert environ['GUNICORN_FD'] == '4,5'
    assert environ['GUNICORN_PID'] == '2'


@mock.patch('os.fork')
def test_arbiter_reexec_limit_parent(fork):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.reexec_pid = ~os.getpid()
    arbiter.reexec()
    assert fork.called is False, "should not fork when there is already a child"


@mock.patch('os.fork')
def test_arbiter_reexec_limit_child(fork):
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.master_pid = ~os.getpid()
    arbiter.reexec()
    assert fork.called is False, "should not fork when arbiter is a child"


@mock.patch('os.fork')
def test_arbiter_calls_worker_exit(mock_os_fork):
    mock_os_fork.return_value = 0

    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.cfg.settings['worker_exit'] = mock.Mock()
    arbiter.pid = None
    mock_worker = mock.Mock()
    arbiter.worker_class = mock.Mock(return_value=mock_worker)
    try:
        arbiter.spawn_worker()
    except SystemExit:
        pass
    arbiter.cfg.worker_exit.assert_called_with(arbiter, mock_worker)


@mock.patch('gunicorn.sock.create_sockets')
@mock.patch('os.fork')
@mock.patch('gunicorn.arbiter.socket')
def test_arbiter_inherits_sockets_when_reuse_port_unavailable(
        mock_socket, mock_os_fork, create_sockets):
    del mock_socket.SO_REUSEPORT
    mock_os_fork.return_value = 0

    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.cfg.settings['reuse_port'].set(True)
    arbiter.LISTENERS = [mock.Mock()]
    arbiter.pid = None
    mock_worker = mock.Mock(sockets=arbiter.LISTENERS)
    arbiter.worker_class = mock.Mock(return_value=mock_worker)

    with pytest.raises(SystemExit) as exc:
        arbiter.spawn_worker()

    assert exc.value.code == 0
    create_sockets.assert_not_called()
    assert mock_worker.sockets is arbiter.LISTENERS
    mock_worker.init_process.assert_called_once_with()


@mock.patch('gunicorn.sock.create_sockets')
@mock.patch('os.fork')
@mock.patch('gunicorn.arbiter.socket')
def test_arbiter_creates_sockets_when_reuse_port_available(
        mock_socket, mock_os_fork, create_sockets):
    mock_socket.SO_REUSEPORT = 15
    mock_os_fork.return_value = 0
    create_sockets.return_value = [mock.Mock()]

    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.cfg.settings['reuse_port'].set(True)
    arbiter.LISTENERS = [mock.Mock()]
    arbiter.pid = None
    mock_worker = mock.Mock(sockets=arbiter.LISTENERS)
    arbiter.worker_class = mock.Mock(return_value=mock_worker)

    with pytest.raises(SystemExit) as exc:
        arbiter.spawn_worker()

    assert exc.value.code == 0
    create_sockets.assert_called_once_with(arbiter.cfg, arbiter.log)
    assert mock_worker.sockets is create_sockets.return_value
    mock_worker.init_process.assert_called_once_with()


@mock.patch('gunicorn.sock.create_sockets')
@mock.patch('os.fork')
@mock.patch('gunicorn.arbiter.socket')
def test_arbiter_inherits_sockets_when_reuse_port_disabled(
        mock_socket, mock_os_fork, create_sockets):
    mock_socket.SO_REUSEPORT = 15
    mock_os_fork.return_value = 0

    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.cfg.settings['reuse_port'].set(False)
    arbiter.LISTENERS = [mock.Mock()]
    arbiter.pid = None
    mock_worker = mock.Mock(sockets=arbiter.LISTENERS)
    arbiter.worker_class = mock.Mock(return_value=mock_worker)

    with pytest.raises(SystemExit) as exc:
        arbiter.spawn_worker()

    assert exc.value.code == 0
    create_sockets.assert_not_called()
    assert mock_worker.sockets is arbiter.LISTENERS
    mock_worker.init_process.assert_called_once_with()


@mock.patch('os.waitpid')
def test_arbiter_reap_workers(mock_os_waitpid):
    mock_os_waitpid.side_effect = [(42, 0), (0, 0)]
    arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
    arbiter.cfg.settings['child_exit'] = mock.Mock()
    mock_worker = mock.Mock()
    arbiter.WORKERS = {42: mock_worker}
    arbiter.reap_workers()
    mock_worker.tmp.close.assert_called_with()
    arbiter.cfg.child_exit.assert_called_with(arbiter, mock_worker)


class PreloadedAppWithEnvSettings(DummyApplication):
    """
    Simple application that makes use of the 'preload' feature to
    start the application before spawning worker processes and sets
    environmental variable configuration settings.
    """

    def load_config(self):
        """Set the 'preload_app' and 'raw_env' settings in order to verify their
        interaction below.
        """
        self.cfg.set('raw_env', [
            'SOME_PATH=/tmp/something', 'OTHER_PATH=/tmp/something/else'])
        self.cfg.set('preload_app', True)

    def wsgi(self):
        """Assert that the expected environmental variables are set when
        the main entry point of this application is called as part of a
        'preloaded' application.
        """
        verify_env_vars()
        return super().wsgi()


def verify_env_vars():
    assert os.getenv('SOME_PATH') == '/tmp/something'
    assert os.getenv('OTHER_PATH') == '/tmp/something/else'


def test_env_vars_available_during_preload():
    """Ensure that configured environmental variables are set during the
    initial set up of the application (called from the .setup() method of
    the Arbiter) such that they are available during the initial loading
    of the WSGI application.
    """
    # Note that we aren't making any assertions here, they are made in the
    # dummy application object being loaded here instead.
    gunicorn.arbiter.Arbiter(PreloadedAppWithEnvSettings())


# ============================================================================
# Signal Handler Registration Tests
# ============================================================================

class TestSignalHandlerRegistration:
    """Tests for signal handler registration during arbiter initialization."""

    def test_init_signals_registers_all_signals(self):
        """Verify that init_signals registers handlers for all expected signals."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        with mock.patch('signal.signal') as mock_signal:
            arbiter.init_signals()

            # Verify all expected signals are registered
            registered_signals = {call[0][0] for call in mock_signal.call_args_list}
            expected_signals = set(arbiter.SIGNALS)
            expected_signals.add(signal.SIGCHLD)

            assert expected_signals.issubset(registered_signals), \
                f"Missing signals: {expected_signals - registered_signals}"

    def test_init_signals_creates_queue(self):
        """Verify that arbiter has a SimpleQueue for signals."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        # Verify SimpleQueue was created
        import queue
        assert isinstance(arbiter.SIG_QUEUE, queue.SimpleQueue)

    def test_sigchld_has_separate_handler(self):
        """Verify that SIGCHLD uses a separate signal handler from other signals."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        with mock.patch('signal.signal') as mock_signal:
            arbiter.init_signals()

            # Find the handler for SIGCHLD - uses signal_chld for async-signal-safety
            sigchld_calls = [c for c in mock_signal.call_args_list
                            if c[0][0] == signal.SIGCHLD]
            assert len(sigchld_calls) == 1
            assert sigchld_calls[0][0][1] == arbiter.signal_chld

            # Find handlers for other signals
            other_calls = [c for c in mock_signal.call_args_list
                          if c[0][0] in arbiter.SIGNALS]
            for call in other_calls:
                assert call[0][1] == arbiter.signal

    def test_signals_list_contains_expected(self):
        """Verify that SIGNALS list contains all expected signal types."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        expected = ['HUP', 'QUIT', 'INT', 'TERM', 'TTIN', 'TTOU',
                    'USR1', 'USR2', 'WINCH']
        for name in expected:
            sig = getattr(signal, f'SIG{name}')
            assert sig in arbiter.SIGNALS, f"SIG{name} not in SIGNALS list"


# ============================================================================
# Signal Queue Tests
# ============================================================================

class TestSignalQueue:
    """Tests for signal queueing and wakeup mechanism using SimpleQueue."""

    def test_signal_queued_on_receipt(self):
        """Verify that signals are queued when the signal handler is called."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        arbiter.signal(signal.SIGHUP, None)

        # Get the signal from the queue
        sig = arbiter.SIG_QUEUE.get_nowait()
        assert sig == signal.SIGHUP

    def test_multiple_signals_queued(self):
        """Verify that multiple signals can be queued."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        # Queue multiple signals
        arbiter.signal(signal.SIGHUP, None)
        arbiter.signal(signal.SIGTERM, None)
        arbiter.signal_chld(signal.SIGCHLD, None)

        signals = []
        while True:
            try:
                signals.append(arbiter.SIG_QUEUE.get_nowait())
            except Exception:
                break

        assert signal.SIGHUP in signals
        assert signal.SIGTERM in signals
        assert signal.SIGCHLD in signals

    def test_wakeup_puts_sentinel(self):
        """Verify that wakeup puts the WAKEUP_REQUEST sentinel to the queue."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        arbiter.wakeup()

        sig = arbiter.SIG_QUEUE.get_nowait()
        assert sig == arbiter.WAKEUP_REQUEST

    def test_wait_for_signals_returns_signals(self):
        """Verify that wait_for_signals returns queued signals."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        # Queue some signals
        arbiter.SIG_QUEUE.put_nowait(signal.SIGHUP)
        arbiter.SIG_QUEUE.put_nowait(signal.SIGTERM)

        signals = arbiter.wait_for_signals(timeout=0.1)

        assert signal.SIGHUP in signals
        assert signal.SIGTERM in signals

    def test_wait_for_signals_filters_wakeup_request(self):
        """Verify that WAKEUP_REQUEST sentinel is filtered from results."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())

        # Queue a wakeup request and a real signal
        arbiter.SIG_QUEUE.put_nowait(arbiter.WAKEUP_REQUEST)
        arbiter.SIG_QUEUE.put_nowait(signal.SIGHUP)

        signals = arbiter.wait_for_signals(timeout=0.1)

        assert arbiter.WAKEUP_REQUEST not in signals
        assert signal.SIGHUP in signals


# ============================================================================
# Reap Workers Tests
# ============================================================================

class TestReapWorkers:
    """Tests for worker reaping and exit status handling."""

    @mock.patch('os.waitpid')
    def test_reap_normal_exit(self, mock_waitpid):
        """Verify that a worker with normal exit (code 0) is properly reaped."""
        mock_waitpid.side_effect = [(42, 0), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        arbiter.reap_workers()

        mock_worker.tmp.close.assert_called_once()
        arbiter.cfg.child_exit.assert_called_once_with(arbiter, mock_worker)
        assert 42 not in arbiter.WORKERS

    @mock.patch('os.waitpid')
    def test_reap_exit_with_error_code(self, mock_waitpid):
        """Verify that a worker exiting with non-zero code is logged."""
        # Exit code 1 (status = 1 << 8 = 256)
        mock_waitpid.side_effect = [(42, 256), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        with mock.patch.object(arbiter.log, 'error') as mock_log:
            arbiter.reap_workers()

        # Should log the error exit
        assert any('exited with code' in str(call) for call in mock_log.call_args_list)

    @mock.patch('os.waitpid')
    def test_reap_worker_boot_error(self, mock_waitpid):
        """Verify that WORKER_BOOT_ERROR causes HaltServer."""
        # Exit code 3 (WORKER_BOOT_ERROR) = status 3 << 8 = 768
        mock_waitpid.side_effect = [(42, 768), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        with pytest.raises(gunicorn.errors.HaltServer) as exc_info:
            arbiter.reap_workers()

        assert exc_info.value.exit_status == gunicorn.arbiter.Arbiter.WORKER_BOOT_ERROR

    @mock.patch('os.waitpid')
    def test_reap_app_load_error(self, mock_waitpid):
        """Verify that APP_LOAD_ERROR causes HaltServer."""
        # Exit code 4 (APP_LOAD_ERROR) = status 4 << 8 = 1024
        mock_waitpid.side_effect = [(42, 1024), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        with pytest.raises(gunicorn.errors.HaltServer) as exc_info:
            arbiter.reap_workers()

        assert exc_info.value.exit_status == gunicorn.arbiter.Arbiter.APP_LOAD_ERROR

    @mock.patch('os.waitpid')
    def test_reap_killed_by_signal(self, mock_waitpid):
        """Verify that a worker killed by signal is properly identified."""
        # Status for SIGTERM (15) killed process
        mock_waitpid.side_effect = [(42, signal.SIGTERM), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        # SIGTERM should be logged as info (expected during graceful shutdown)
        with mock.patch.object(arbiter.log, 'info') as mock_log:
            arbiter.reap_workers()

        # Should log the signal
        assert any('SIGTERM' in str(call) for call in mock_log.call_args_list)

    @mock.patch('os.waitpid')
    def test_reap_killed_by_sigkill_oom_hint(self, mock_waitpid):
        """Verify that SIGKILL adds OOM hint to log message."""
        # Status for SIGKILL (9) killed process
        mock_waitpid.side_effect = [(42, signal.SIGKILL), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        with mock.patch.object(arbiter.log, 'error') as mock_log:
            arbiter.reap_workers()

        # Should include OOM hint
        log_messages = ' '.join(str(call) for call in mock_log.call_args_list)
        assert 'out of memory' in log_messages.lower()

    @mock.patch('os.waitpid')
    def test_reap_unknown_child_is_not_reported_as_worker(self, mock_waitpid):
        """An orphan reparented onto gunicorn is not a worker exit."""
        # pid 30740 exits with code 23, and was never a worker
        mock_waitpid.side_effect = [(30740, 23 << 8), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        arbiter.WORKERS = {}

        with mock.patch.object(arbiter.log, 'error') as mock_error, \
             mock.patch.object(arbiter.log, 'debug') as mock_debug:
            arbiter.reap_workers()

        mock_error.assert_not_called()
        arbiter.cfg.child_exit.assert_not_called()
        debug_messages = ' '.join(str(call) for call in mock_debug.call_args_list)
        assert '30740' in debug_messages

    @mock.patch('os.waitpid')
    def test_reap_unknown_child_killed_by_signal(self, mock_waitpid):
        """An orphan killed by SIGKILL does not get the OOM hint."""
        mock_waitpid.side_effect = [(12345, signal.SIGKILL), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        arbiter.WORKERS = {}

        with mock.patch.object(arbiter.log, 'error') as mock_error:
            arbiter.reap_workers()

        mock_error.assert_not_called()

    @mock.patch('os.waitpid')
    def test_reap_unknown_child_boot_error_does_not_halt(self, mock_waitpid):
        """An orphan exiting with WORKER_BOOT_ERROR must not stop the server."""
        boot_error = gunicorn.arbiter.Arbiter.WORKER_BOOT_ERROR
        mock_waitpid.side_effect = [(30740, boot_error << 8), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        arbiter.WORKERS = {}

        arbiter.reap_workers()

    @mock.patch('os.waitpid')
    def test_reap_mixed_worker_and_unknown_child(self, mock_waitpid):
        """A real worker is still reported when an orphan is reaped first."""
        mock_waitpid.side_effect = [
            (99999, 1 << 8),   # orphan, exit code 1
            (42, 1 << 8),      # real worker, exit code 1
            (0, 0),
        ]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        with mock.patch.object(arbiter.log, 'error') as mock_error:
            arbiter.reap_workers()

        errors = ' '.join(str(call) for call in mock_error.call_args_list)
        assert '99999' not in errors
        assert '42' in errors
        mock_worker.tmp.close.assert_called_once()
        arbiter.cfg.child_exit.assert_called_once_with(arbiter, mock_worker)
        assert 42 not in arbiter.WORKERS

    @mock.patch('os.waitpid')
    def test_reap_dirty_arbiter_is_reported_as_itself(self, mock_waitpid):
        """The dirty arbiter is not a worker and not an unknown child."""
        mock_waitpid.side_effect = [(777, 23 << 8), (0, 0)]

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.settings['child_exit'] = mock.Mock()
        arbiter.WORKERS = {}
        arbiter.dirty_arbiter_pid = 777
        arbiter.dirty_arbiter = mock.Mock()

        with mock.patch.object(arbiter.log, 'error') as mock_error:
            arbiter.reap_workers()

        errors = ' '.join(str(call) for call in mock_error.call_args_list)
        assert 'Dirty arbiter' in errors
        assert 'Worker' not in errors
        assert arbiter.dirty_arbiter_pid == 0
        assert arbiter.dirty_arbiter is None
        arbiter.cfg.child_exit.assert_not_called()


# ============================================================================
# SIGHUP Reload Tests
# ============================================================================

class TestSighupReload:
    """Tests for SIGHUP (reload) handling."""

    @mock.patch('gunicorn.arbiter.Arbiter.spawn_worker')
    @mock.patch('gunicorn.arbiter.Arbiter.manage_workers')
    def test_reload_spawns_new_workers(self, mock_manage, mock_spawn):
        """Verify that reload spawns the configured number of workers."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.set('workers', 3)
        arbiter.LISTENERS = [mock.Mock()]
        arbiter.pidfile = None
        # Mock app.reload to prevent it from resetting config
        arbiter.app.reload = mock.Mock()
        # Mock setup to prevent it from resetting num_workers
        arbiter.setup = mock.Mock()

        arbiter.reload()

        assert mock_spawn.call_count == 3

    @mock.patch('gunicorn.arbiter.Arbiter.spawn_worker')
    @mock.patch('gunicorn.arbiter.Arbiter.manage_workers')
    def test_reload_calls_manage_workers(self, mock_manage, mock_spawn):
        """Verify that reload calls manage_workers after spawning."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.set('workers', 1)
        arbiter.LISTENERS = [mock.Mock()]
        arbiter.pidfile = None

        arbiter.reload()

        mock_manage.assert_called_once()

    @mock.patch('gunicorn.arbiter.Arbiter.spawn_worker')
    @mock.patch('gunicorn.arbiter.Arbiter.manage_workers')
    def test_reload_logs_hang_up(self, mock_manage, mock_spawn):
        """Verify that handle_hup logs the hang up message."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = [mock.Mock()]
        arbiter.pidfile = None

        with mock.patch.object(arbiter.log, 'info') as mock_log:
            arbiter.handle_hup()

        # Check that "Hang up" was logged
        assert any('Hang up' in str(call) for call in mock_log.call_args_list)

    @mock.patch('gunicorn.arbiter.Arbiter.spawn_worker')
    @mock.patch('gunicorn.arbiter.Arbiter.manage_workers')
    def test_reload_reapplies_logger_config(self, mock_manage, mock_spawn):
        """Verify that reload re-applies the logger configuration (#3353)."""
        app = ReloadableConfigApplication()
        arbiter = gunicorn.arbiter.Arbiter(app)
        arbiter.LISTENERS = [mock.Mock()]
        arbiter.pidfile = None
        logger = arbiter.log
        assert logger.loglevel == logging.INFO

        app.settings_override = {'loglevel': 'debug'}
        arbiter.reload()

        # the logger object is kept, its configuration is refreshed
        assert arbiter.log is logger
        assert arbiter.log.loglevel == logging.DEBUG
        assert arbiter.log.error_log.level == logging.DEBUG

    @mock.patch('gunicorn.arbiter.Arbiter.spawn_worker')
    @mock.patch('gunicorn.arbiter.Arbiter.manage_workers')
    def test_reload_reapplies_logconfig_dict(self, mock_manage, mock_spawn,
                                             tmp_path):
        """Verify that reload re-reads logconfig_dict (#3353)."""
        app = ReloadableConfigApplication()
        arbiter = gunicorn.arbiter.Arbiter(app)
        arbiter.LISTENERS = [mock.Mock()]
        arbiter.pidfile = None
        try:
            app.settings_override = {
                'logconfig_dict': {
                    'version': 1,
                    'disable_existing_loggers': False,
                    'root': {'level': 'WARNING', 'handlers': ['console']},
                    'formatters': {'fmt': {'format': '[RELOADED] %(message)s'}},
                    'handlers': {
                        'console': {
                            'class': 'logging.StreamHandler',
                            'formatter': 'fmt',
                            'stream': 'ext://sys.stderr',
                        },
                        'error_file': {
                            'class': 'logging.FileHandler',
                            'filename': str(tmp_path / 'error.log'),
                            'formatter': 'fmt',
                        },
                    },
                    'loggers': {
                        'gunicorn.error': {
                            'handlers': ['error_file'],
                            'level': 'DEBUG',
                            'propagate': False,
                        },
                    },
                },
            }

            arbiter.reload()
            arbiter.log.error('after reload')

            contents = (tmp_path / 'error.log').read_text()
            assert '[RELOADED] after reload' in contents
        finally:
            # don't leak the dictConfig handlers into other tests
            for handler in list(arbiter.log.error_log.handlers):
                arbiter.log.error_log.removeHandler(handler)

    @mock.patch('gunicorn.arbiter.Arbiter.spawn_worker')
    @mock.patch('gunicorn.arbiter.Arbiter.manage_workers')
    def test_reload_invalid_logconfig_keeps_previous(self, mock_manage,
                                                     mock_spawn, capsys):
        """An invalid logconfig on reload is not fatal: the error is reported
        and the previous logger configuration is kept (#3353)."""
        app = ReloadableConfigApplication()
        arbiter = gunicorn.arbiter.Arbiter(app)
        arbiter.LISTENERS = [mock.Mock()]
        arbiter.pidfile = None
        logger = arbiter.log
        assert logger.loglevel == logging.INFO

        app.settings_override = {
            'loglevel': 'debug',
            'logconfig_dict': {
                'version': 1,
                'handlers': {'broken': {'class': 'no.such.Handler'}},
            },
        }
        with mock.patch.object(logger, 'error') as mock_error:
            arbiter.reload()

        # the master survived and still uses the previous logger configuration
        assert arbiter.log is logger
        assert arbiter.log.cfg is not arbiter.cfg
        assert logger.loglevel == logging.INFO
        assert logger.error_log.level == logging.INFO
        # the failure is reported on stderr and through the restored logger
        assert 'reloading the logger configuration failed' in \
            capsys.readouterr().err
        assert any('reloading the logger configuration failed' in str(call)
                   for call in mock_error.call_args_list)


# ============================================================================
# Worker Lifecycle Tests
# ============================================================================

class TestWorkerLifecycle:
    """Tests for worker spawning, killing, and lifecycle management."""

    @mock.patch('os.fork')
    def test_spawn_worker_adds_to_workers_dict(self, mock_fork):
        """Verify that spawn_worker adds the worker to WORKERS dict."""
        mock_fork.return_value = 12345  # Non-zero = parent process

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.WORKERS = {}
        arbiter.pid = os.getpid()
        arbiter.LISTENERS = []

        pid = arbiter.spawn_worker()

        assert pid == 12345
        assert 12345 in arbiter.WORKERS
        assert arbiter.WORKERS[12345].age == arbiter.worker_age

    def test_kill_worker_sends_signal(self):
        """Verify that kill_worker sends the specified signal."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        mock_worker = mock.Mock()
        arbiter.WORKERS = {42: mock_worker}

        with mock.patch('os.kill') as mock_kill:
            arbiter.kill_worker(42, signal.SIGTERM)

        mock_kill.assert_called_once_with(42, signal.SIGTERM)

    def test_murder_workers_sends_sigabrt_first(self):
        """Verify that murder_workers sends SIGABRT on first timeout."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.timeout = 30

        mock_worker = mock.Mock()
        mock_worker.aborted = False
        # Simulate timeout by returning a very old update time
        mock_worker.tmp.last_update.return_value = 0
        arbiter.WORKERS = {42: mock_worker}

        with mock.patch('time.monotonic', return_value=100), \
             mock.patch.object(arbiter, 'kill_worker') as mock_kill:
            arbiter.murder_workers()

        mock_kill.assert_called_once_with(42, signal.SIGABRT)
        assert mock_worker.aborted is True

    def test_murder_workers_sends_sigkill_second(self):
        """Verify that murder_workers sends SIGKILL on second timeout."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.timeout = 30

        mock_worker = mock.Mock()
        mock_worker.aborted = True  # Already aborted once
        mock_worker.tmp.last_update.return_value = 0
        arbiter.WORKERS = {42: mock_worker}

        with mock.patch('time.monotonic', return_value=100), \
             mock.patch.object(arbiter, 'kill_worker') as mock_kill:
            arbiter.murder_workers()

        mock_kill.assert_called_once_with(42, signal.SIGKILL)


# ============================================================================
# Dirty Arbiter Orphan Cleanup Tests
# ============================================================================

class TestDirtyArbiterOrphanCleanup:
    """Tests for dirty arbiter orphan detection and cleanup."""

    def test_get_dirty_pidfile_path(self):
        """Verify pidfile path is generated correctly."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.proc_name = 'myapp'

        path = arbiter._get_dirty_pidfile_path()

        import tempfile
        expected = os.path.join(tempfile.gettempdir(), 'gunicorn-dirty-myapp.pid')
        assert path == expected

    def test_get_dirty_pidfile_path_sanitizes_name(self):
        """Verify special characters in proc_name are sanitized."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.proc_name = 'my/app name'

        path = arbiter._get_dirty_pidfile_path()

        import tempfile
        expected = os.path.join(tempfile.gettempdir(), 'gunicorn-dirty-my_app_name.pid')
        assert path == expected

    def test_get_dirty_pidfile_path_uses_proc_name_not_cfg(self):
        """Verify pidfile path uses self.proc_name for USR2 compatibility.

        During USR2, self.proc_name becomes 'myapp.2' while self.cfg.proc_name
        stays 'myapp'. Using self.proc_name ensures new and old dirty arbiters
        have different PID file paths.
        """
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.set('proc_name', 'myapp')
        arbiter.proc_name = 'myapp.2'  # Simulates USR2 child

        path = arbiter._get_dirty_pidfile_path()

        import tempfile
        # Should use self.proc_name, not self.cfg.proc_name
        expected = os.path.join(tempfile.gettempdir(), 'gunicorn-dirty-myapp.2.pid')
        assert path == expected

    def test_cleanup_orphaned_skipped_during_usr2(self):
        """Verify cleanup is skipped during USR2 upgrade (master_pid != 0)."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.master_pid = 12345  # Indicates USR2 upgrade in progress

        with mock.patch.object(arbiter, '_get_dirty_pidfile_path') as mock_path:
            arbiter._cleanup_orphaned_dirty_arbiter()

        # Should not even check the pidfile path
        mock_path.assert_not_called()

    def test_cleanup_orphaned_no_pidfile(self):
        """Verify cleanup handles missing pidfile gracefully."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.master_pid = 0

        with mock.patch('os.path.lexists', return_value=False):
            # Should not raise any exception
            arbiter._cleanup_orphaned_dirty_arbiter()

    def _orphan_setup(self, tmp_path, pid="12345"):
        from gunicorn.dirty.pidfile import write_pidfile
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.master_pid = 0
        pidfile = str(tmp_path / "gunicorn-dirty-test.pid")
        write_pidfile(pidfile, pid)
        return arbiter, pidfile

    @mock.patch('gunicorn.dirty.pidfile.process_owned_by_us', return_value=True)
    @mock.patch('os.kill')
    def test_cleanup_orphaned_kills_existing_process(self, mock_kill, _owned, tmp_path):
        """Verify cleanup kills orphaned dirty arbiter process."""
        arbiter, pidfile = self._orphan_setup(tmp_path)
        # First kill(pid, 0) succeeds (process exists), then SIGTERM causes exit
        mock_kill.side_effect = [None, None, OSError(3, "No such process")]

        with mock.patch.object(arbiter, '_get_dirty_pidfile_path', return_value=pidfile), \
             mock.patch('time.sleep'):
            arbiter._cleanup_orphaned_dirty_arbiter()

        assert mock_kill.call_args_list[0] == mock.call(12345, 0)
        assert mock_kill.call_args_list[1] == mock.call(12345, signal.SIGTERM)
        assert not os.path.exists(pidfile)

    @mock.patch('gunicorn.dirty.pidfile.process_owned_by_us', return_value=True)
    @mock.patch('os.kill', return_value=None)
    def test_cleanup_orphaned_sigkill_if_sigterm_fails(self, mock_kill, _owned, tmp_path):
        """Verify cleanup sends SIGKILL if SIGTERM doesn't work."""
        arbiter, pidfile = self._orphan_setup(tmp_path)

        with mock.patch.object(arbiter, '_get_dirty_pidfile_path', return_value=pidfile), \
             mock.patch('time.sleep'):
            arbiter._cleanup_orphaned_dirty_arbiter()

        kill_calls = [c for c in mock_kill.call_args_list if c[0][1] == signal.SIGKILL]
        assert len(kill_calls) == 1

    @mock.patch('gunicorn.dirty.pidfile.process_owned_by_us', return_value=False)
    @mock.patch('os.kill')
    def test_cleanup_orphaned_stale_pidfile_no_process(self, mock_kill, _owned, tmp_path):
        """A stale pidfile whose process is gone is removed, nothing signalled."""
        arbiter, pidfile = self._orphan_setup(tmp_path)

        with mock.patch.object(arbiter, '_get_dirty_pidfile_path', return_value=pidfile):
            arbiter._cleanup_orphaned_dirty_arbiter()

        mock_kill.assert_not_called()
        assert not os.path.exists(pidfile)

    @pytest.mark.parametrize("plant", ["world_writable", "symlink", "other_owner"])
    @mock.patch('gunicorn.dirty.pidfile.process_owned_by_us', return_value=True)
    @mock.patch('os.kill')
    def test_cleanup_orphaned_ignores_untrusted_pidfile(self, mock_kill, _owned, plant, tmp_path):
        """A pidfile this user did not create must never make gunicorn signal
        a process: the file lives in the shared temporary directory."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.master_pid = 0
        pidfile = str(tmp_path / "gunicorn-dirty-test.pid")
        target = str(tmp_path / "target")
        with open(target, "w") as f:
            f.write("12345")
        if plant == "world_writable":
            os.rename(target, pidfile)
            os.chmod(pidfile, 0o666)
        elif plant == "symlink":
            os.symlink(target, pidfile)
        else:
            os.rename(target, pidfile)

        uid = os.geteuid() + (1 if plant == "other_owner" else 0)
        with mock.patch.object(arbiter, '_get_dirty_pidfile_path', return_value=pidfile), \
             mock.patch('gunicorn.dirty.pidfile.os.geteuid', return_value=uid), \
             mock.patch.object(arbiter.log, 'warning') as warning:
            arbiter._cleanup_orphaned_dirty_arbiter()

        mock_kill.assert_not_called()
        assert os.path.lexists(pidfile)
        assert warning.called

    @mock.patch('gunicorn.dirty.DirtyArbiter')
    @mock.patch('os.fork')
    def test_spawn_dirty_arbiter_calls_cleanup(self, mock_fork, mock_dirty_arbiter):
        """Verify spawn_dirty_arbiter calls orphan cleanup before spawning."""
        mock_fork.return_value = 12345  # Parent process
        mock_arbiter_instance = mock.Mock()
        mock_arbiter_instance.socket_path = '/tmp/test.sock'
        mock_dirty_arbiter.return_value = mock_arbiter_instance

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.set('dirty_workers', 1)
        arbiter.cfg.set('dirty_apps', ['test:app'])

        with mock.patch.object(arbiter, '_cleanup_orphaned_dirty_arbiter') as mock_cleanup, \
             mock.patch.object(arbiter, '_get_dirty_pidfile_path', return_value='/tmp/test.pid'), \
             mock.patch('gunicorn.dirty.set_dirty_socket_path'):
            arbiter.spawn_dirty_arbiter()

        mock_cleanup.assert_called_once()

    @mock.patch('os.fork')
    def test_spawn_dirty_arbiter_passes_pidfile(self, mock_fork):
        """Verify spawn_dirty_arbiter passes pidfile to DirtyArbiter."""
        mock_fork.return_value = 12345  # Parent process

        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.cfg.set('dirty_workers', 1)
        arbiter.cfg.set('dirty_apps', ['test:app'])

        pidfile_path = '/tmp/gunicorn-dirty-test.pid'
        # Note: DirtyArbiter is now lazily imported in spawn_dirty_arbiter(),
        # so we mock it in gunicorn.dirty where it's defined
        with mock.patch.object(arbiter, '_cleanup_orphaned_dirty_arbiter'), \
             mock.patch.object(arbiter, '_get_dirty_pidfile_path', return_value=pidfile_path), \
             mock.patch('gunicorn.dirty.DirtyArbiter') as mock_dirty_arbiter, \
             mock.patch('gunicorn.dirty.set_dirty_socket_path'):
            mock_arbiter_instance = mock.Mock()
            mock_arbiter_instance.socket_path = '/tmp/test.sock'
            mock_dirty_arbiter.return_value = mock_arbiter_instance

            arbiter.spawn_dirty_arbiter()

            # Verify DirtyArbiter was called with pidfile parameter
            mock_dirty_arbiter.assert_called_once()
            call_kwargs = mock_dirty_arbiter.call_args[1]
            assert call_kwargs.get('pidfile') == pidfile_path


class TestStartSignalRestoration:
    """Tests that Arbiter.start() restores signal handlers on startup failure."""

    def test_start_restores_signals_on_socket_failure(self):
        """Custom, SIG_IGN, and SIGCHLD handlers are restored when sock.create_sockets raises."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}

        def custom_handler(_sig, _frame):
            pass

        def custom_chld_handler(_sig, _frame):
            pass

        try:
            signal.signal(signal.SIGUSR1, custom_handler)
            signal.signal(signal.SIGUSR2, signal.SIG_IGN)
            signal.signal(signal.SIGCHLD, custom_chld_handler)
            expected = {s: signal.getsignal(s) for s in tracked}
            with mock.patch(
                'gunicorn.arbiter.sock.create_sockets',
                side_effect=OverflowError('bind(): port must be 0-65535.'),
            ):
                with pytest.raises(OverflowError):
                    arbiter.start()
            for s in tracked:
                assert signal.getsignal(s) == expected[s], (
                    f"Signal {s} was not restored after startup failure"
                )
            assert not arbiter._prev_signals
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_start_restores_signals_on_system_exit(self):
        """Signal handlers are restored when startup exits via SystemExit."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}

        def custom_handler(_sig, _frame):
            pass

        try:
            signal.signal(signal.SIGUSR1, custom_handler)
            expected = {s: signal.getsignal(s) for s in tracked}
            with mock.patch(
                'gunicorn.arbiter.sock.create_sockets',
                side_effect=SystemExit(1),
            ):
                with pytest.raises(SystemExit):
                    arbiter.start()
            for s in tracked:
                assert signal.getsignal(s) == expected[s]
            assert not arbiter._prev_signals
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_start_restores_signals_on_check_config_failure(self):
        """Signal handlers are restored when worker_class.check_config raises."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}
        worker_cls = mock.Mock()
        worker_cls.check_config.side_effect = RuntimeError('bad worker config')
        arbiter.worker_class = worker_cls
        try:
            with mock.patch(
                'gunicorn.arbiter.sock.create_sockets',
                return_value=[],
            ):
                with pytest.raises(RuntimeError, match='bad worker config'):
                    arbiter.start()
            for s in tracked:
                assert signal.getsignal(s) == saved[s]
            assert not arbiter._prev_signals
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_start_restores_signals_on_spawn_dirty_arbiter_failure(self):
        """Signal handlers are restored when spawn_dirty_arbiter raises."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        arbiter.cfg.set('dirty_workers', 1)
        arbiter.cfg.set('dirty_apps', ['test:app'])
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}
        try:
            with mock.patch('gunicorn.arbiter.sock.create_sockets', return_value=[]), \
                 mock.patch.object(
                     arbiter,
                     'spawn_dirty_arbiter',
                     side_effect=RuntimeError('dirty spawn failed'),
                 ):
                with pytest.raises(RuntimeError, match='dirty spawn failed'):
                    arbiter.start()
            for s in tracked:
                assert signal.getsignal(s) == saved[s]
            assert not arbiter._prev_signals
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_start_skips_restore_in_forked_child(self):
        """A forked child exiting via SystemExit does not trigger master signal rollback."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        arbiter.cfg.set('dirty_workers', 1)
        arbiter.cfg.set('dirty_apps', ['test:app'])
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}
        current_pid = [os.getpid()]

        def simulate_child_exit():
            current_pid[0] += 1
            raise SystemExit(0)

        try:
            with mock.patch('gunicorn.arbiter.sock.create_sockets', return_value=[]), \
                 mock.patch.object(arbiter, 'spawn_dirty_arbiter', side_effect=simulate_child_exit), \
                 mock.patch.object(arbiter, '_restore_signals') as mock_restore, \
                 mock.patch('gunicorn.arbiter.os.getpid', side_effect=lambda: current_pid[0]):
                with pytest.raises(SystemExit):
                    arbiter.start()
            mock_restore.assert_not_called()
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_start_restores_signals_on_when_ready_failure(self):
        """Signal handlers are restored when when_ready hook raises."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}

        def custom_handler(_sig, _frame):
            pass

        def failing_hook(_server):
            raise RuntimeError('when_ready failed')

        arbiter.cfg.set('when_ready', failing_hook)
        try:
            signal.signal(signal.SIGUSR1, custom_handler)
            expected = {s: signal.getsignal(s) for s in tracked}
            with mock.patch(
                'gunicorn.arbiter.sock.create_sockets',
                return_value=[],
            ):
                with pytest.raises(RuntimeError, match='when_ready failed'):
                    arbiter.start()
            for s in tracked:
                assert signal.getsignal(s) == expected[s]
            assert not arbiter._prev_signals
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_start_on_starting_failure_does_not_touch_signals(self):
        """When on_starting raises before init_signals, signals are untouched."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}

        def failing_on_starting(_server):
            raise RuntimeError('on_starting failed')

        arbiter.cfg.set('on_starting', failing_on_starting)
        with mock.patch.object(arbiter, 'init_signals') as mock_init:
            with pytest.raises(RuntimeError, match='on_starting failed'):
                arbiter.start()
        mock_init.assert_not_called()
        for s in tracked:
            assert signal.getsignal(s) == saved[s]
        assert not arbiter._prev_signals

    def test_start_clears_prev_signals_on_success(self):
        """Successful start() releases saved signal handler references."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter.LISTENERS = []
        tracked = list(arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}
        try:
            with mock.patch('gunicorn.arbiter.sock.create_sockets', return_value=[]):
                arbiter.start()
            assert not arbiter._prev_signals
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)

    def test_init_signals_restores_on_partial_failure(self):
        """Partially registered handlers are rolled back if signal.signal fails."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        calls = []

        def fake_signal(sig, handler):
            calls.append((sig, handler))
            if len(calls) == 1:
                return 'prev_0'
            if len(calls) == 2:
                return None  # simulate C-level handler unknown to Python
            if len(calls) == 3:
                raise ValueError('signal only works in main thread')
            return signal.SIG_DFL

        with mock.patch('signal.signal', side_effect=fake_signal):
            with pytest.raises(ValueError, match='main thread'):
                arbiter.init_signals()

        assert calls[3:] == [(arbiter.SIGNALS[0], 'prev_0')]
        assert not arbiter._prev_signals

    def test_init_signals_restores_on_sigchld_failure(self):
        """All SIGNALS are rolled back if registering SIGCHLD fails."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        restored = []

        def fake_signal(sig, handler):
            if sig == signal.SIGCHLD and handler == arbiter.signal_chld:
                raise ValueError('sigchld failed')
            if handler == arbiter.signal:
                return f'prev_{sig}'
            restored.append((sig, handler))
            return signal.SIG_DFL

        with mock.patch('signal.signal', side_effect=fake_signal):
            with pytest.raises(ValueError, match='sigchld failed'):
                arbiter.init_signals()

        assert restored == [(s, f'prev_{s}') for s in arbiter.SIGNALS]
        assert not arbiter._prev_signals

    def test_init_signals_repeated_preserves_original_handlers(self):
        """Repeated init_signals() calls keep the original pre-gunicorn handlers."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        current = {s: f'orig_{s}' for s in list(arbiter.SIGNALS) + [signal.SIGCHLD]}

        def fake_signal(sig, handler):
            prev = current[sig]
            current[sig] = handler
            return prev

        with mock.patch('signal.signal', side_effect=fake_signal):
            arbiter.init_signals()
            arbiter.init_signals()
            arbiter._restore_signals()

        for s in list(arbiter.SIGNALS) + [signal.SIGCHLD]:
            assert current[s] == f'orig_{s}'
        assert not arbiter._prev_signals

    def test_restore_signals_isolates_per_signal_errors(self):
        """An error restoring one signal does not prevent restoring the rest."""
        arbiter = gunicorn.arbiter.Arbiter(DummyApplication())
        arbiter._prev_signals = {
            signal.SIGHUP: 'prev_hup',
            signal.SIGTERM: 'prev_term',
        }
        restored = []

        def fake_signal(sig, handler):
            if sig == signal.SIGHUP:
                raise OSError('restore failed')
            restored.append((sig, handler))
            return signal.SIG_DFL

        with mock.patch('signal.signal', side_effect=fake_signal):
            arbiter._restore_signals()

        assert restored == [(signal.SIGTERM, 'prev_term')]
        assert not arbiter._prev_signals

    def test_base_application_startup_failure_preserves_subprocess(self):
        """Real BaseApplication bind failure restores signals and leaves subprocess working."""
        import subprocess
        from gunicorn.app.base import BaseApplication

        class FailingApp(BaseApplication):
            def init(self, parser, opts, args):
                return None

            def load_config(self):
                self.cfg.set('bind', ['localhost:-1'])

            def load(self):
                return DummyApplication().wsgi()

        tracked = list(gunicorn.arbiter.Arbiter.SIGNALS) + [signal.SIGCHLD]
        saved = {s: signal.getsignal(s) for s in tracked}
        try:
            with pytest.raises(OverflowError):
                FailingApp().run()
            for s in tracked:
                assert signal.getsignal(s) == saved[s]
            proc = subprocess.run('exit 1', shell=True, capture_output=True, text=True, check=False)
            assert proc.returncode == 1
        finally:
            for s, handler in saved.items():
                if handler is not None:
                    signal.signal(s, handler)
