"""Contract tests for bounded Ubuntu Session idle return, without real SSH or RCA."""
import importlib.util
import os
from pathlib import Path
import unittest
import sys
from unittest import mock

PATH=Path(__file__).resolve().parents[1]/'.github/scripts/session_idle.py'
sys.path.insert(0, str(PATH.parent))
SPEC=importlib.util.spec_from_file_location('session_idle',PATH)
assert SPEC and SPEC.loader
idle=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(idle)

class Clock:
    def __init__(self, now=0): self.now=now
    def time(self): return self.now
    def sleep(self, seconds): self.now+=seconds

@unittest.skipUnless(sys.platform == "linux", "Ubuntu Runner idle policy only")
class SessionIdleTests(unittest.TestCase):
    def setUp(self):
        # A real fixed Runner may execute these contract tests. Never inherit
        # its actual Session paths or lifecycle settings into offline fixtures.
        import tempfile
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"RUNNER_TEMP":root}, clear=True))

    def fixed_stop_env(self):
        os.environ.update(GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted",
                          GITHUB_WORKFLOW="ubuntu", GITHUB_REPOSITORY="example/renamed-session-repo",
                          ATTEMPT_ID="attempt-one", GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="1",
                          SESSION_TAILSCALE_HOSTNAME="session-ubuntu")
        (Path(os.environ["RUNNER_TEMP"]) / "session-rca").mkdir(mode=0o700)

    def test_runner_lifecycle_does_not_depend_on_repository_name(self):
        self.fixed_stop_env()
        self.assertTrue(idle.reviewed_runner())
        os.environ["GITHUB_REPOSITORY"] = "another-owner/another-name"
        self.assertTrue(idle.reviewed_runner())

    def test_explicit_stop_waits_for_request_shell_then_uses_snapshot_path(self):
        self.fixed_stop_env()
        clock = Clock(1000)
        with mock.patch.object(idle.time, "time", clock.time), \
             mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "read_agent", side_effect=lambda: {
                 "state": "busy" if clock.now < 1010 else "idle", "last_activity_ms": 1000000}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "prepare_idle_stop", return_value=True) as stop:
            self.assertEqual(idle.submit_stop("request-one")["state"], "pending")
            self.assertEqual(idle.hold_until(1300, 1000000), "requested")
            self.assertEqual(clock.now, 1010)
            stop.assert_called_once_with(1000000, 1010000, False, snapshot=True)
            self.assertEqual(idle.read_stop_request(idle.stop_request_path("request-one"))["state"], "stopping")

    def test_stop_cli_submits_and_returns_without_waiting_for_hold(self):
        import json
        import subprocess
        self.fixed_stop_env()
        def invoke(action):
            return json.loads(subprocess.run(
                [sys.executable, str(PATH), action, "cli-request"],
                check=True, capture_output=True, text=True, timeout=3).stdout)
        accepted = invoke("request-stop")
        self.assertEqual(accepted, {"request_id":"cli-request","state":"pending","reason":""})
        self.assertEqual(invoke("stop-status"), accepted)
        self.assertEqual(invoke("request-stop"), accepted)

    def test_stop_request_scope_and_duplicate_id(self):
        self.fixed_stop_env()
        with mock.patch.object(idle.time, "time", return_value=1000):
            first = idle.submit_stop("same-id")
        with mock.patch.object(idle.time, "time", return_value=1020):
            self.assertEqual(idle.submit_stop("same-id"), first)
        path = idle.stop_request_path("same-id")
        self.assertTrue(idle.private_object(path, "file", 0o600))
        idle.stop_receipt([(path, first)], "blocked", "freeze-unconfirmed")
        self.assertEqual(idle.submit_stop("same-id")["state"], "blocked")
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "2"}):
            self.assertIsNone(idle.read_stop_request(path))
            self.assertEqual(idle.pending_stop_requests(set()), [])
            with self.assertRaises(ValueError):
                idle.submit_stop("same-id")
        with mock.patch.dict(os.environ, {"SESSION_TAILSCALE_HOSTNAME": "temporary"}):
            with self.assertRaises(ValueError):
                idle.submit_stop("different")
        with self.assertRaises(ValueError):
            idle.submit_stop("../invalid")

    def test_stop_request_blocks_busy_unknown_expired_and_deadline(self):
        self.fixed_stop_env()
        for index, (agent, ssh, gui, age, end, reason) in enumerate([
            ("busy", "clear", "clear", 0, 1300, "rca-busy"),
            ("unknown", "clear", "clear", 0, 1300, "rca-unknown"),
            (None, "clear", "clear", 0, 1300, "rca-unknown"),
            ("idle", "busy", "clear", 0, 1300, "ssh-busy"),
            ("idle", "unknown", "clear", 0, 1300, "ssh-unknown"),
            ("idle", "clear", "busy", 0, 1300, "gui-busy"),
            ("idle", "clear", "unknown", 0, 1300, "gui-unknown"),
            ("idle", "clear", "clear", 31, 1300, "expired"),
            ("idle", "clear", "clear", -1, 1300, "expired"),
            ("idle", "clear", "clear", 0, 1060, "deadline"),
        ]):
            with self.subTest(reason=reason):
                rid = f"case-{index}"
                with mock.patch.object(idle.time, "time", return_value=1000-age):
                    idle.submit_stop(rid)
                clock = Clock(1000)
                with mock.patch.object(idle.time, "time", clock.time), \
                     mock.patch.object(idle.time, "sleep", clock.sleep), \
                     mock.patch.object(idle, "read_agent", return_value=None if agent is None else {
                         "state": agent, "last_activity_ms": None}), \
                     mock.patch.object(idle, "ssh_state", return_value=ssh), \
                     mock.patch.object(idle, "gui_operation", return_value=gui), \
                     mock.patch.object(idle, "prepare_idle_stop") as stop:
                    self.assertEqual(idle.hold_until(end, 1000000), "deadline")
                    stop.assert_not_called()
                result = idle.read_stop_request(idle.stop_request_path(rid))
                self.assertEqual((result["state"], result["reason"]), ("blocked", reason))

    def test_explicit_freeze_failure_is_not_retried(self):
        self.fixed_stop_env()
        clock = Clock(1000)
        with mock.patch.object(idle.time, "time", clock.time), \
             mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "prepare_idle_stop", return_value=False) as stop:
            idle.submit_stop("one")
            idle.submit_stop("two")
            self.assertEqual(idle.hold_until(1300, 1000000), "deadline")
            stop.assert_called_once()
            for rid in ("one", "two"):
                self.assertEqual(idle.submit_stop(rid)["reason"], "freeze-unconfirmed")

    def test_explicit_receipt_failure_cannot_retry_or_strand_frozen_session(self):
        self.fixed_stop_env()
        for failed_state in ("checking", "blocked", "stopping"):
            with self.subTest(failed_state=failed_state):
                clock = Clock(1000)
                actual_write = idle.write_stop_request
                def write(path, value, **kwargs):
                    if value["state"] == failed_state:
                        raise OSError("fixture")
                    return actual_write(path, value, **kwargs)
                with mock.patch.object(idle.time, "time", clock.time), \
                     mock.patch.object(idle.time, "sleep", clock.sleep), \
                     mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
                     mock.patch.object(idle, "ssh_state", side_effect=lambda:
                         "busy" if failed_state=="blocked" and clock.now==1000 else "clear"), \
                     mock.patch.object(idle, "prepare_idle_stop", return_value=True) as stop, \
                     mock.patch.object(idle, "write_stop_request", side_effect=write):
                    rid = "receipt-" + failed_state
                    idle.submit_stop(rid)
                    self.assertEqual(idle.hold_until(1300, 1000000),
                                     "requested" if failed_state=="stopping" else "deadline")
                    if failed_state == "stopping":
                        stop.assert_called_once()
                    else:
                        stop.assert_not_called()
                idle.stop_request_path(rid).unlink()

    def test_idle_setting_defaults_to_30_and_rejects_invalid_values(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(idle.idle_timeout_ms(), 30 * 60 * 1000)
        for value, minutes in (("1", 1), ("5", 5), ("30", 30), ("300", 300)):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": value}):
                self.assertEqual(idle.idle_timeout_ms(), minutes * 60 * 1000)
        for value in ("", "0", "301", "-5", "5.5", "none", " 30", "9999"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": value}):
                with self.assertRaises(ValueError):
                    idle.idle_timeout_ms()

    def test_custom_idle_window_and_absolute_deadline(self):
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "5"}), \
             mock.patch.object(idle.time, 'time', clock.time), mock.patch.object(idle.time, 'sleep', clock.sleep), \
             mock.patch.object(idle, 'read_agent', return_value={'state': 'idle', 'last_activity_ms': None}), \
             mock.patch.object(idle, 'ssh_state', return_value='clear'), \
             mock.patch.object(idle, 'prepare_idle_stop', return_value=True) as stopping:
            self.assertEqual(idle.hold_until(1000 + 1200, 1000 * 1000), 'idle')
            self.assertGreaterEqual(clock.now, 1300)
            self.assertLess(clock.now, 1310)
            stopping.assert_called_once()
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "60"}), \
             mock.patch.object(idle.time, 'time', clock.time), mock.patch.object(idle.time, 'sleep', clock.sleep), \
             mock.patch.object(idle, 'read_agent', return_value={'state': 'idle', 'last_activity_ms': None}), \
             mock.patch.object(idle, 'ssh_state', return_value='clear'), \
             mock.patch.object(idle, 'prepare_idle_stop') as stopping:
            self.assertEqual(idle.hold_until(1000 + 1200, 1000 * 1000), 'deadline')
            stopping.assert_not_called()

    def test_idle_exit_after_thirty_minutes_not_before(self):
        clock=Clock(1000)
        with mock.patch.object(idle.time,'time',clock.time), mock.patch.object(idle.time,'sleep',clock.sleep), \
             mock.patch.object(idle,'read_agent',return_value={'state':'idle','last_activity_ms':None}), \
             mock.patch.object(idle,'ssh_state',return_value='clear'), \
             mock.patch.object(idle,'prepare_idle_stop',return_value=True) as stopping:
            self.assertEqual(idle.hold_until(1000+300*60,1000*1000), 'idle')
            self.assertGreaterEqual(clock.now,1000+1800)
            self.assertLess(clock.now,1000+1810)
            stopping.assert_called_once()
    def test_real_activity_resets_window_but_not_job_deadline(self):
        clock=Clock(1000)
        with mock.patch.object(idle.time,'time',clock.time), mock.patch.object(idle.time,'sleep',clock.sleep), \
             mock.patch.object(idle,'read_agent',side_effect=lambda:{'state':'idle','last_activity_ms':1010*1000 if clock.now>=1010 else None}), \
             mock.patch.object(idle,'ssh_state',return_value='clear'), \
             mock.patch.object(idle,'prepare_idle_stop',return_value=True):
            self.assertEqual(idle.hold_until(1000+2000,1000*1000),'idle')
            self.assertGreaterEqual(clock.now,1010+1800)

    def test_idle_clock_restarts_when_observed_ssh_busy_or_unknown_clears(self):
        for initial in ("busy", "unknown"):
            with self.subTest(initial=initial):
                clock = Clock(1000)
                state = lambda: initial if clock.now < 1020 else "clear"
                with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1",
                                                   "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu"}), \
                     mock.patch.object(idle.time, "time", clock.time), \
                     mock.patch.object(idle.time, "sleep", clock.sleep), \
                     mock.patch.object(idle, "known_bootstrap_failure", return_value=False), \
                     mock.patch.object(idle, "reviewed_runner", return_value=True), \
                     mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
                     mock.patch.object(idle, "ssh_state", side_effect=state), \
                     mock.patch.object(idle, "ssh_journal_activity", return_value=None), \
                     mock.patch.object(idle, "prepare_idle_stop", return_value=True) as stop:
                    self.assertEqual(idle.hold_until(3000, 1_000_000), "idle")
                    self.assertEqual(clock.now, 1080)
                    stop.assert_called_once_with(1_020_000, 1_080_000, False)

    def test_short_ssh_activity_between_samples_restarts_idle_clock_from_journal(self):
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1",
                                           "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu"}), \
             mock.patch.object(idle.time, "time", clock.time), \
             mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "known_bootstrap_failure", return_value=False), \
             mock.patch.object(idle, "reviewed_runner", return_value=True), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "ssh_journal_activity", side_effect=[1_050_000, None, None]), \
             mock.patch.object(idle, "prepare_idle_stop", return_value=True) as stop:
            self.assertEqual(idle.hold_until(3000, 1_000_000), "idle")
            self.assertEqual(clock.now, 1110)
            stop.assert_called_once_with(1_050_000, 1_110_000, False)

    def test_journal_read_failure_retries_without_restarting_the_idle_window(self):
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1",
                                           "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu"}), \
             mock.patch.object(idle.time, "time", clock.time), \
             mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "known_bootstrap_failure", return_value=False), \
             mock.patch.object(idle, "reviewed_runner", return_value=True), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "ssh_journal_activity", side_effect=[idle.JournalEvidenceUnavailable(), None, None]), \
             mock.patch.object(idle, "prepare_idle_stop", return_value=True) as stop:
            self.assertEqual(idle.hold_until(3000, 1_000_000), "idle")
            self.assertEqual(clock.now, 1070)
            stop.assert_called_once_with(1_000_000, 1_070_000, False)

    def test_final_journal_read_failure_retries_without_restarting_the_idle_window(self):
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1",
                                           "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu"}), \
             mock.patch.object(idle.time, "time", clock.time), \
             mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "known_bootstrap_failure", return_value=False), \
             mock.patch.object(idle, "reviewed_runner", return_value=True), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "ssh_journal_activity", return_value=None), \
             mock.patch.object(idle, "prepare_idle_stop",
                               side_effect=[idle.JournalEvidenceUnavailable(), True]) as stop:
            self.assertEqual(idle.hold_until(2000, 1_000_000), "idle")
            self.assertEqual(clock.now, 1070)
            self.assertEqual(stop.call_count, 2)
    def test_unknown_agent_never_causes_early_stop(self):
        clock=Clock(1000)
        with mock.patch.object(idle.time,'time',clock.time), mock.patch.object(idle.time,'sleep',clock.sleep), \
             mock.patch.object(idle,'read_agent',return_value=None), \
             mock.patch.object(idle,'ssh_state',return_value='clear'), \
             mock.patch.object(idle,'prepare_idle_stop') as stopping:
            self.assertEqual(idle.hold_until(1020,1000*1000),'deadline')
            stopping.assert_not_called()
    def test_gui_client_disconnect_starts_fresh_idle_window(self):
        clock = Clock(1000)
        for state in ("busy", "unknown"):
            clock.now = 1000
            with mock.patch.object(idle.time, "time", clock.time), mock.patch.object(idle.time, "sleep", clock.sleep), \
                 mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
                 mock.patch.object(idle, "ssh_state", return_value="clear"), \
                 mock.patch.object(idle, "gui_operation", side_effect=lambda _:state if clock.now<1600 else "clear"), \
                 mock.patch.object(idle, "prepare_idle_stop", return_value=True):
                self.assertEqual(idle.hold_until(5000,1000000),"idle")
                self.assertEqual(clock.now,3400)

    def test_gui_freeze_busy_preserves_access_and_releases_gate(self):
        with mock.patch.object(idle, "gui_present", return_value=True), \
             mock.patch.object(idle, "exchange", side_effect=["ready","released"]) as exchange, \
             mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
             mock.patch.object(idle, "gui_operation", side_effect=["busy","clear"]) as gui, \
             mock.patch.object(idle, "close_browser_access") as close:
            self.assertFalse(idle.prepare_idle_stop(1000,2000000,False))
            self.assertEqual([call.args[0] for call in exchange.call_args_list],["browser-freeze","release"])
            self.assertEqual([call.args[0] for call in gui.call_args_list],["freeze","release"])
            close.assert_not_called()

    def test_gui_stop_freezes_all_ingress_before_close_and_seal(self):
        events=[]
        def exchange(command):
            events.append(command)
            return {"browser-freeze":"ready","snapshot-freeze":"ready","verify-frozen":"ready"}[command]
        with mock.patch.object(idle, "gui_present", return_value=True), \
             mock.patch.object(idle, "exchange", side_effect=exchange), \
             mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
             mock.patch.object(idle, "gui_operation", side_effect=lambda cmd:events.append(cmd) or "clear"), \
             mock.patch.object(idle, "stop_ssh_ingress", side_effect=lambda:events.append("ssh-freeze") or True), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "close_browser_access", side_effect=lambda:events.append("close") or True):
            self.assertTrue(idle.prepare_idle_stop(1000,2000000,False))
            self.assertEqual(events,["browser-freeze","freeze","ssh-freeze","connection_state","close","snapshot-freeze","verify-frozen","connection_state","stop"])

    def test_gui_close_failure_does_not_authorize_normal_stop(self):
        events=[]
        def exchange(command):
            events.append(command)
            return {"browser-freeze":"ready","browser-close":"failed",
                    "snapshot-freeze":"ready","verify-frozen":"ready","release":"released"}[command]
        with mock.patch.object(idle, "gui_present", return_value=True), \
             mock.patch.object(idle, "exchange", side_effect=exchange), \
             mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
             mock.patch.object(idle, "gui_operation", side_effect=lambda cmd:events.append(cmd) or "clear"), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=True), \
             mock.patch.object(idle, "restore_ssh_ingress", return_value=True), \
             mock.patch.object(idle, "ssh_state", return_value="clear"):
            self.assertFalse(idle.prepare_idle_stop(1000,2000000,False,snapshot=True))
            self.assertNotIn("snapshot-freeze",events)
            self.assertNotIn("stop",events)
            self.assertIn("release",events)

    def test_authenticated_ssh_resets_window_after_disconnect(self):
        clock=Clock(1000)
        with mock.patch.object(idle.time,'time',clock.time), mock.patch.object(idle.time,'sleep',clock.sleep), \
             mock.patch.object(idle,'read_agent',return_value={'state':'idle','last_activity_ms':None}), \
             mock.patch.object(idle,'ssh_state',side_effect=lambda:'busy' if clock.now<1600 else 'clear'), \
             mock.patch.object(idle,'prepare_idle_stop',return_value=True):
            self.assertEqual(idle.hold_until(5000,1000*1000),'idle')
            self.assertGreaterEqual(clock.now,1600+1800-10)
    def test_freeze_rechecks_and_releases_on_ssh_reauthentication(self):
        observed=[]
        with mock.patch.object(idle,'exchange',side_effect=lambda cmd:observed.append(cmd) or ('ready' if cmd=='idle-freeze' else 'released')), \
             mock.patch.object(idle,'read_agent',return_value={'state':'idle','last_activity_ms':None}), \
             mock.patch.object(idle,'stop_ssh_ingress',return_value=True), \
             mock.patch.object(idle,'restore_ssh_ingress') as restore, \
             mock.patch.object(idle,'ssh_state',return_value='busy'):
            self.assertFalse(idle.prepare_idle_stop(1000,2000000,False))
            self.assertIn('release',observed)
            restore.assert_called_once()

    def test_snapshot_drain_polls_lost_reply_and_verifies_fence(self):
        with mock.patch.object(idle, "exchange", side_effect=["draining", None, "ready", "ready"]) as exchange, \
             mock.patch.object(idle.time, "sleep"), \
             mock.patch.object(idle, "read_agent", return_value={"state":"idle","last_activity_ms":None}), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=True), \
             mock.patch.object(idle, "ssh_state", return_value="clear"):
            self.assertTrue(idle.prepare_idle_stop(1000, 2000, False, snapshot=True))
            self.assertEqual([c.args[0] for c in exchange.call_args_list],
                             ["snapshot-freeze", "snapshot-freeze", "snapshot-freeze", "verify-frozen"])

    def test_snapshot_initial_busy_does_not_release_other_freeze(self):
        with mock.patch.object(idle, "exchange", return_value="busy") as exchange, \
             mock.patch.object(idle, "stop_ssh_ingress") as stop:
            self.assertFalse(idle.prepare_idle_stop(1000, 2000, False, snapshot=True))
            exchange.assert_called_once_with("snapshot-freeze")
            stop.assert_not_called()

    def test_snapshot_drain_failure_releases_own_freeze(self):
        with mock.patch.object(idle, "exchange", side_effect=["draining", "busy", "released"]) as exchange, \
             mock.patch.object(idle.time, "sleep"), \
             mock.patch.object(idle, "stop_ssh_ingress") as stop:
            self.assertFalse(idle.prepare_idle_stop(1000, 2000, False, snapshot=True))
            exchange.assert_called_with("release")
            stop.assert_not_called()

    def test_snapshot_budget_applies_only_to_fixed_session_with_browser(self):
        import tempfile
        for enabled, hostname, has_profile, expected in [
            ("1","session-ubuntu",True,"snapshot"),
            ("1","temporary",True,"deadline"),
            ("0","session-ubuntu",True,"deadline"),
            ("1","session-ubuntu",False,"deadline"),
        ]:
            with self.subTest(enabled=enabled, hostname=hostname, has_profile=has_profile), tempfile.TemporaryDirectory() as root:
                if has_profile:
                    (Path(root)/"session-rca"/"browser-data"/"browser-profile").mkdir(parents=True)
                clock = Clock(1000)
                with mock.patch.dict(os.environ, {"RUNNER_TEMP":root, "SESSION_BROWSER_CACHE_READY":enabled,
                                "SESSION_TAILSCALE_HOSTNAME":hostname, "SESSION_IDLE_MINUTES":"30"}), \
                     mock.patch.object(idle.time,"time",clock.time), mock.patch.object(idle.time,"sleep",clock.sleep), \
                     mock.patch.object(idle,"known_bootstrap_failure",return_value=False), \
                     mock.patch.object(idle,"read_agent",return_value={"state":"busy","last_activity_ms":1000000}), \
                     mock.patch.object(idle,"ssh_state",return_value="clear"), \
                     mock.patch.object(idle,"prepare_idle_stop",return_value=True) as stopping:
                    self.assertEqual(idle.hold_until(1120,1000000),expected)
                    if expected == "snapshot":
                        stopping.assert_called_once_with(1000000,1060000,False,snapshot=True)
                    else:
                        stopping.assert_not_called()
    def test_ssh_session_classification_including_no_tty_and_unauthenticated(self):
        import getpass
        user=getpass.getuser()
        for args,expected,final in [
            (f"runner sshd sshd: {user}@notty", "busy",False),
            (f"runner sshd sshd: {user}@pts/0", "busy",True),
            ("root sshd sshd: [accepted]", "clear",False),
            ("root sshd sshd: [accepted]", "unknown",True),
            ("root sshd /usr/sbin/sshd -D", "clear",False),
            ("runner sleep sleep 30", "clear",True),
        ]:
            with self.subTest(args=args,final=final),mock.patch.object(idle.subprocess,'run',
                return_value=mock.Mock(stdout=args)),mock.patch.object(idle.getpass,'getuser',return_value=user):
                self.assertEqual(idle.ssh_state(final),expected)

    def test_ssh_journal_uses_only_current_user_events_from_sshd_processes(self):
        import json
        since = 1_700_000_000_000
        until = since + 60_000
        records = [
            {"_COMM": "sshd", "__REALTIME_TIMESTAMP": str((since + 10_000) * 1000),
             "MESSAGE": "Accepted password for runner from 192.0.2.5 port 4000 ssh2"},
            {"_COMM": "sshd-session", "_SYSTEMD_UNIT": "session-8.scope",
             "__REALTIME_TIMESTAMP": str((since + 20_000) * 1000),
             "MESSAGE": "pam_unix(sshd:session): session opened for user runner(uid=1001) by (uid=0)"},
            {"_COMM": "sshd", "__REALTIME_TIMESTAMP": str((since + 50_000) * 1000),
             "MESSAGE": "pam_unix(sshd:session): session closed for user runner"},
            {"_COMM": "sshd", "__REALTIME_TIMESTAMP": str((since + 55_000) * 1000),
             "MESSAGE": "Accepted password for another-user from 192.0.2.8 port 4100 ssh2"},
            {"_COMM": "sshd", "__REALTIME_TIMESTAMP": str((since + 58_000) * 1000),
             "MESSAGE": "Failed password for runner from 192.0.2.9 port 4200 ssh2"},
            {"_COMM": "cron", "__REALTIME_TIMESTAMP": str((since + 59_000) * 1000),
             "MESSAGE": "Accepted password for runner from 192.0.2.10 port 4300 ssh2"},
            {"_COMM": "sshd", "__REALTIME_TIMESTAMP": str((since + 59_500) * 1000),
             "MESSAGE": "pam_unix(sshd:session): session closed for user runner2"},
            {"_COMM": "sshd", "__REALTIME_TIMESTAMP": str((until + 1) * 1000),
             "MESSAGE": "Accepted password for runner from 192.0.2.11 port 4400 ssh2"},
        ]
        probe = json.dumps({"_BOOT_ID": "current", "__REALTIME_TIMESTAMP": str(since * 1000)})
        with mock.patch.object(idle.getpass, "getuser", return_value="runner"), \
             mock.patch.object(idle.subprocess, "run", side_effect=[
                 mock.Mock(stdout=probe, stderr=""),
                 mock.Mock(stdout="\n".join(json.dumps(record) for record in records), stderr="")]):
            self.assertEqual(idle.ssh_journal_activity(since, until), since + 50_000)

    def test_ssh_journal_read_failure_is_unknown_and_query_is_time_bounded(self):
        import json
        since = 1_700_000_000_000
        until = since + 60_000
        probe = json.dumps({"_BOOT_ID": "current", "__REALTIME_TIMESTAMP": "1700000000000000"})
        with mock.patch.object(idle.subprocess, "run", side_effect=[
                mock.Mock(stdout=probe, stderr=""), mock.Mock(stdout="", stderr="")]) as run:
            self.assertIsNone(idle.ssh_journal_activity(since, until))
        self.assertEqual(run.call_count, 2)
        probe_args, args = [call.args[0] for call in run.call_args_list]
        self.assertEqual(probe_args[:4], ["journalctl", "--system", "--boot", "--lines=1"])
        self.assertNotIn("--quiet", args)
        self.assertIn("--system", args)
        self.assertEqual(args[0], "journalctl")
        self.assertIn("--boot", args)
        self.assertIn("--since", args)
        self.assertIn("--until", args)
        self.assertIn("_COMM=sshd", args)
        self.assertIn("_COMM=sshd-session", args)
        self.assertNotIn("sudo", args)
        with mock.patch.object(idle.subprocess, "run", side_effect=PermissionError):
            with self.assertRaises(idle.JournalEvidenceUnavailable):
                idle.ssh_journal_activity(since, until)
        with mock.patch.object(idle.subprocess, "run", return_value=mock.Mock(
                stdout="", stderr="")) as unavailable:
            with self.assertRaises(idle.JournalEvidenceUnavailable):
                idle.ssh_journal_activity(since, until)
            unavailable.assert_called_once()
        with mock.patch.object(idle.subprocess, "run", return_value=mock.Mock(
                stdout=probe, stderr="No journal files were opened due to insufficient permissions.")):
            with self.assertRaises(idle.JournalEvidenceUnavailable):
                idle.ssh_journal_activity(since, until)

    def test_final_idle_freeze_rechecks_journal_after_ssh_ingress_stops(self):
        events = []
        current = int(idle.time.time() * 1000)
        def exchange(command):
            events.append(command)
            return "ready" if command == "idle-freeze" else "released"
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1",
                                           "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu"}), \
             mock.patch.object(idle, "fixed_ubuntu_runner", return_value=True), \
             mock.patch.object(idle, "exchange", side_effect=exchange), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "stop_ssh_ingress", side_effect=lambda: events.append("ssh-stop") or True), \
             mock.patch.object(idle, "restore_ssh_ingress", side_effect=lambda: events.append("ssh-restore") or True), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "ssh_journal_activity",
                               side_effect=lambda *_: events.append("journal") or current - 1000):
            self.assertFalse(idle.prepare_idle_stop(1_000_000, 2_000_000, False))
        self.assertLess(events.index("ssh-stop"), events.index("journal"))
        self.assertLess(events.index("journal"), events.index("ssh-restore"))
        self.assertIn("release", events)

    def test_snapshot_stop_does_not_require_ssh_journal_evidence(self):
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1",
                                           "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu"}), \
             mock.patch.object(idle, "fixed_ubuntu_runner", return_value=True), \
             mock.patch.object(idle, "exchange", return_value="ready"), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=True), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "ssh_journal_activity") as journal:
            self.assertTrue(idle.prepare_idle_stop(1_000_000, 2_000_000, False, snapshot=True))
            journal.assert_not_called()

    def test_agent_snapshot_identity_age_and_permissions_are_not_guessed(self):
        import json,os
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            settings={'GITHUB_ACTIONS':'true','RUNNER_ENVIRONMENT':'github-hosted',
                      'GITHUB_WORKFLOW':'ubuntu','GITHUB_REPOSITORY':'example/renamed-session-repo',
                      'ATTEMPT_ID':'11111111-1111-4111-8111-111111111111',
                      'GITHUB_RUN_ID':'100','GITHUB_RUN_ATTEMPT':'1','RUNNER_TEMP':tmp}
            now=1700000000000
            valid={'attempt_id':settings['ATTEMPT_ID'],'github_run_id':100,'github_run_attempt':1,
                   'observed_at_ms':now,'last_activity_ms':None,'state':'idle'}
            with mock.patch.dict(os.environ,settings,clear=True),mock.patch.object(idle.time,'time',return_value=now/1000):
                for payload,expected in [(valid,True),({**valid,'github_run_id':101},False),
                                         ({**valid,'observed_at_ms':now-60000},False),
                                         ({**valid,'last_activity_ms':now+40000},False),
                                         ({**valid,'state':'unexpected'},False)]:
                    with self.subTest(payload=payload),mock.patch.object(idle,'exchange',return_value=json.dumps(payload)):
                        self.assertEqual(idle.read_agent() is not None,expected)
                marker=Path(tmp)/'session-rca-known-failed'
                marker.write_bytes(b'failed\n')
                marker.chmod(0o600)
                os.environ['SESSION_RCA_OUTCOME']='failure'
                self.assertTrue(idle.known_bootstrap_failure())
                marker.chmod(0o644)
                self.assertFalse(idle.known_bootstrap_failure())

    def test_ssh_shutdown_requires_non_killing_systemd_configuration(self):
        with mock.patch.object(idle.subprocess,'run',return_value=mock.Mock(stdout='control-group\n')), \
             mock.patch.object(idle,'systemctl') as systemctl:
            self.assertFalse(idle.stop_ssh_ingress())
            systemctl.assert_not_called()
        with mock.patch.object(idle.subprocess,'run',side_effect=[
                mock.Mock(stdout='process\n'),mock.Mock(stdout='')]), \
             mock.patch.object(idle,'systemctl') as systemctl:
            self.assertTrue(idle.stop_ssh_ingress())
            systemctl.assert_called_once_with('stop','ssh.socket','ssh.service')

    def test_cancelled_idle_stop_reports_both_failed_recoveries(self):
        observed = []
        def exchange(command):
            observed.append(command)
            return "ready" if command == "idle-freeze" else None
        with mock.patch.object(idle, "exchange", side_effect=exchange), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=False), \
             mock.patch.object(idle, "restore_ssh_ingress", return_value=False) as restore:
            with self.assertRaisesRegex(RuntimeError, "SSH.*RCA"):
                idle.prepare_idle_stop(1000, 2000000, False)
            restore.assert_called_once()
            self.assertIn("release", observed)

    def test_recovery_failure_never_retries_idle_or_ends_active_hold_early(self):
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1"}), \
             mock.patch.object(idle.time, "time", clock.time), mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "exchange", side_effect=lambda cmd: "ready" if cmd == "idle-freeze" else None), \
             mock.patch.object(idle, "restore_ssh_ingress", return_value=False), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=False) as stopping:
            with self.assertRaisesRegex(RuntimeError, "SSH.*RCA"):
                idle.hold_until(1120, 1000 * 1000)
            self.assertEqual(clock.now, 1120)
            stopping.assert_called_once()

    def test_ssh_restore_requires_exact_tailnet_listener(self):
        for listener, expected in (
            ("LISTEN 0 128 100.64.0.7:22 0.0.0.0:*\n", True),
            ("LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n", False),
            ("", False),
        ):
            with self.subTest(listener=listener), mock.patch.object(idle, "systemctl"), \
                 mock.patch.object(idle, "stop_ssh_ingress", return_value=True), \
                 mock.patch.object(idle.subprocess, "run", side_effect=[
                     mock.Mock(stdout="100.64.0.7\n"), mock.Mock(stdout=listener)]):
                self.assertEqual(idle.restore_ssh_ingress(), expected)

    def test_real_private_socket_lost_freeze_ack_is_released(self):
        import socket
        import tempfile
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "session-rca"
            root.mkdir(mode=0o700)
            path = root / "upgrade.sock"
            observed = []
            frozen = []
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(path))
                path.chmod(0o600)
                server.listen(2)
                server.settimeout(3)
                def accept():
                    try:
                        for _ in range(2):
                            conn, _ = server.accept()
                            with conn:
                                conn.settimeout(1)
                                with conn.makefile("rb") as wire:
                                    command = wire.readline(128)
                                observed.append(command)
                                if command == b"idle-freeze\n":
                                    frozen.append(True)
                                    # Close without replying after applying the freeze.
                                elif command == b"release\n":
                                    frozen.clear()
                                    conn.sendall(b"released\n")
                    except OSError:
                        pass
                thread = threading.Thread(target=accept, daemon=True)
                thread.start()
                try:
                    with mock.patch.dict(os.environ, {"RUNNER_TEMP": tmp}), \
                         mock.patch.object(idle, "reviewed_runner", return_value=True), \
                         mock.patch.object(idle, "stop_ssh_ingress") as stopping:
                        self.assertFalse(idle.prepare_idle_stop(1000, 2000000, False))
                        stopping.assert_not_called()
                finally:
                    thread.join(4)
                self.assertEqual(observed, [b"idle-freeze\n", b"release\n"])
                self.assertFalse(frozen)

    def test_definite_busy_does_not_release_a_freeze_it_never_acquired(self):
        with mock.patch.object(idle, "exchange", return_value="busy") as exchange, \
             mock.patch.object(idle, "stop_ssh_ingress") as stop:
            self.assertFalse(idle.prepare_idle_stop(1000, 2000000, False))
            exchange.assert_called_once_with("idle-freeze")
            stop.assert_not_called()

    def test_ssh_recovery_exception_does_not_skip_rca_release(self):
        with mock.patch.object(idle, "exchange", side_effect=lambda cmd: "ready" if cmd == "idle-freeze" else "released") as exchange, \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=False), \
             mock.patch.object(idle, "restore_ssh_ingress", side_effect=RuntimeError("private detail")):
            with self.assertRaisesRegex(RuntimeError, "SSH ingress"):
                idle.prepare_idle_stop(1000, 2000000, False)
            exchange.assert_called_with("release")

    def test_non_tailnet_restoration_closes_ingress_or_refuses_continued_hold(self):
        listener = "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n"
        for closed in (True, False):
            with self.subTest(closed=closed), mock.patch.object(idle, "systemctl"), \
                 mock.patch.object(idle.subprocess, "run", side_effect=[
                     mock.Mock(stdout="100.64.0.7\n"), mock.Mock(stdout=listener)]), \
                 mock.patch.object(idle, "stop_ssh_ingress", return_value=closed) as stop:
                if closed:
                    self.assertFalse(idle.restore_ssh_ingress())
                else:
                    with self.assertRaisesRegex(RuntimeError, "SSH ingress"):
                        idle.restore_ssh_ingress()
                stop.assert_called_once()

    def test_unconfirmed_unsafe_listener_releases_rca_and_does_not_hold(self):
        clock = Clock(1000)
        with mock.patch.dict(os.environ, {"SESSION_IDLE_MINUTES": "1"}), \
             mock.patch.object(idle.time, "time", clock.time), mock.patch.object(idle.time, "sleep", clock.sleep), \
             mock.patch.object(idle, "read_agent", return_value={"state": "idle", "last_activity_ms": None}), \
             mock.patch.object(idle, "ssh_state", return_value="clear"), \
             mock.patch.object(idle, "exchange", side_effect=lambda cmd: "ready" if cmd == "idle-freeze" else "released") as exchange, \
             mock.patch.object(idle, "systemctl"), \
             mock.patch.object(idle.subprocess, "run", side_effect=[
                 mock.Mock(stdout="100.64.0.7\n"), mock.Mock(stdout="LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n")]), \
             mock.patch.object(idle, "stop_ssh_ingress", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "SSH ingress"):
                idle.hold_until(1120, 1000 * 1000)
            self.assertEqual(clock.now, 1060)
            exchange.assert_called_with("release")

    def test_partial_start_and_unknown_listener_are_fenced(self):
        import subprocess
        for readback in ("LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n", OSError("private detail")):
            effect = readback if isinstance(readback, Exception) else mock.Mock(stdout=readback)
            with self.subTest(readback=type(readback)), mock.patch.object(idle, "systemctl", side_effect=subprocess.CalledProcessError(1, "start")), \
                 mock.patch.object(idle.subprocess, "run", side_effect=[mock.Mock(stdout="100.64.0.7\n"), effect]), \
                 mock.patch.object(idle, "stop_ssh_ingress", return_value=True) as stop:
                self.assertFalse(idle.restore_ssh_ingress())
                stop.assert_called_once()
