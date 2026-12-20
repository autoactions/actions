"""Offline tests for shared GitHub Session protocol (no real secrets or network)."""
import importlib.util
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / ".github/scripts/session_action.py"
sys.path.insert(0,str(PATH.parent))
SPEC = importlib.util.spec_from_file_location("session_action", PATH)
assert SPEC is not None and SPEC.loader is not None
session = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(session)
import github_action as action


def assert_status(stage):
    if stage == "ready":
        session.assert_ready()
    else:
        action.assert_status(stage)

ATTEMPT = "11111111-1111-4111-8111-111111111111"
DISPATCH = "22222222-2222-4222-8222-222222222222"
AUDIENCE = "workflow-github-action"
REAL_DISCOVER_AUDIENCE = action.discover_audience



class _MemoryReply:
    status = 200
    def __init__(self, data):
        import io
        self.stream = io.BytesIO(json.dumps(data).encode("utf-8"))
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, size=-1):
        return self.stream.read(size)

class SessionProtocolTests(unittest.TestCase):
    def setUp(self):
        # Existing protocol tests isolate signed Claim transport from the
        # separate, independently tested public discovery request.
        patcher = mock.patch.object(action, "discover_audience", return_value=AUDIENCE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def settings(self):
        return {
            "ATTEMPT_ID": ATTEMPT,
            "DISPATCH_ID": DISPATCH,
            "CAPABILITY_ID": "github.action",
            "WORKFLOW_ACTION_CLAIM_URL": "https://example.test/github/action/claim",
            "RUNNER_TEMP": tempfile.gettempdir(),
        }

    def test_task_protocol_can_run_without_any_session_module(self):
        import subprocess
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            standalone = Path(directory) / "github_action.py"
            shutil.copyfile(PATH.with_name("github_action.py"), standalone)
            # A valid Task operation must reach the existing identity check,
            # without importing any Session code or accessing the network.
            for stage in ("claim", "result"):
                with self.subTest(stage=stage):
                    completed = subprocess.run(
                        [sys.executable, str(standalone), stage],
                        env={**os.environ, "ATTEMPT_ID": ""},
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(completed.returncode, 1)
                    self.assertIn("configuration_invalid", completed.stderr)
                    self.assertNotIn("ModuleNotFoundError", completed.stderr)

    def test_configuration_checks_strict_server_identity(self):
        with mock.patch.dict(os.environ, self.settings(), clear=True):
            self.assertEqual(action.configuration(),
                             (ATTEMPT, AUDIENCE, "https://example.test/github/action/claim"))
        for name, value in [
            ("CAPABILITY_ID", "github.other"),
            ("ATTEMPT_ID", "not-a-uuid"),
            ("WORKFLOW_ACTION_CLAIM_URL", "http://example.test/github/action/claim"),
            ("WORKFLOW_ACTION_CLAIM_URL", "https://user:pass@example.test/github/action/claim"),
            ("WORKFLOW_ACTION_CLAIM_URL", "https://example.test/github/action/ready"),
            ("WORKFLOW_ACTION_CLAIM_URL", "https://example.test/github/action/claim?a=1"),
        ]:
            changed = self.settings()
            changed[name] = value
            with mock.patch.dict(os.environ, changed, clear=True):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    action.configuration()

    @unittest.skipUnless(os.name == "posix", "Web Session private POSIX files")
    def test_tunnel_credentials_use_oidc_and_private_token_file(self):
        import contextlib
        import io
        import stat
        with tempfile.TemporaryDirectory() as path:
            env = {**self.settings(), "RUNNER_TEMP": path, "GITHUB_WORKFLOW": "chrome",
                   "DURATION_MINUTES": "7"}
            token = "fixture-native-connector-token"
            reply = _MemoryReply({"result": "tunnel_credentials",
                                  "origin": "https://chrome.sessions.example.invalid", "token": token})
            stdout = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(session, "session_deadline", return_value=10**10), \
                 mock.patch.object(action, "github_token", return_value="signed-jwt"), \
                 mock.patch.object(action.OPENER, "open", return_value=reply) as opening, \
                 contextlib.redirect_stdout(stdout):
                session.prepare_tunnel_credentials()
                request = opening.call_args.args[0]
                self.assertEqual(request.full_url, "https://example.test/github/action/tunnel")
                self.assertEqual(json.loads(request.data), {"attemptId": ATTEMPT, "durationMinutes": 7})
                self.assertEqual(request.get_header("Authorization"), "Bearer signed-jwt")
                with self.assertRaisesRegex(ValueError, "already_prepared"):
                    session.prepare_tunnel_credentials()
                self.assertEqual(opening.call_count, 1)
            root = Path(path) / "session-tunnel-credentials"
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((root / "token").stat().st_mode), 0o600)
            self.assertEqual((root / "token").read_text(), token + "\n")
            self.assertEqual((root / "origin").read_text(), "https://chrome.sessions.example.invalid\n")
            self.assertNotIn(token, stdout.getvalue())

    @unittest.skipUnless(os.name == "posix", "Web Session private POSIX files")
    def test_tunnel_credentials_reject_wrong_service_response_and_expired_job(self):
        with tempfile.TemporaryDirectory() as path:
            env = {**self.settings(), "RUNNER_TEMP": path, "GITHUB_WORKFLOW": "chrome",
                   "DURATION_MINUTES": "7"}
            origin = "https://chrome.sessions.example.invalid"
            data = {"result": "tunnel_credentials", "origin": origin, "token": "fixture"}
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(session, "session_deadline", return_value=10**10), \
                 mock.patch.object(action, "github_token", return_value="signed-jwt"):
                for change in [{"origin": "https://code-server.sessions.example.invalid"},
                               {"origin": "https://chrome.trycloudflare.com"},
                               {"origin": origin + "/evil"}, {"token": "bad\nsecret"},
                               {"unexpected": True}]:
                    with self.subTest(change=change), \
                         mock.patch.object(action.OPENER, "open", return_value=_MemoryReply({**data, **change})):
                        with self.assertRaisesRegex(ValueError, "credential_unavailable"):
                            session.prepare_tunnel_credentials()
                    self.assertFalse((Path(path) / "session-tunnel-credentials").exists())
                with mock.patch.object(session, "session_deadline", return_value=0), \
                     mock.patch.object(action.OPENER, "open") as opening:
                    with self.assertRaisesRegex(ValueError, "session_expired"):
                        session.prepare_tunnel_credentials()
                    opening.assert_not_called()
                os.environ["GITHUB_WORKFLOW"] = "media-download"
                with mock.patch.object(action.OPENER, "open") as opening:
                    with self.assertRaisesRegex(ValueError, "service_invalid"):
                        session.prepare_tunnel_credentials()
                    opening.assert_not_called()

    def test_signed_result_uses_shared_bounded_private_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "receipt.json"
            result_path.write_text('{"phase":"completed","status":"succeeded"}', encoding="utf-8")
            result_path.chmod(0o600)
            env = {
                **self.settings(),
                "RUNNER_TEMP": temp,
                "TASK_RESULT_FILE": str(result_path),
                "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example.test/oidc",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-secret",
            }
            response = _MemoryReply({"result": "recorded"})
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(action, "github_token", return_value="signed-jwt"), \
                 mock.patch.object(action.OPENER, "open", return_value=response) as opening:
                action.submit_result()
            request = opening.call_args.args[0]
            self.assertEqual(request.full_url, "https://example.test/github/action/result")
            self.assertEqual(request.get_header("Authorization"), "Bearer signed-jwt")
            body = json.loads(request.data)
            self.assertEqual(body["attemptId"], ATTEMPT)
            self.assertEqual(body["result"], {"phase": "completed", "status": "succeeded"})

    def test_signed_result_supports_windows_without_posix_uid_api(self):
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "receipt.json"
            result_path.write_text('{"status":"succeeded"}', encoding="utf-8")
            result_path.chmod(0o600)
            env = {
                **self.settings(),
                "RUNNER_TEMP": temp,
                "TASK_RESULT_FILE": str(result_path),
                "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example.test/oidc",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-secret",
            }
            response = _MemoryReply({"result": "recorded"})
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(session.os, "getuid", None, create=True), \
                 mock.patch.object(action, "github_token", return_value="signed-jwt"), \
                 mock.patch.object(action.OPENER, "open", return_value=response):
                action.submit_result()

    def test_signed_result_retries_ambiguous_post_with_exact_same_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "receipt.json"
            result_path.write_text('{"status":"unknown"}', encoding="utf-8")
            result_path.chmod(0o600)
            env = {
                **self.settings(),
                "RUNNER_TEMP": temp,
                "TASK_RESULT_FILE": str(result_path),
                "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example.test/oidc",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-secret",
            }
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(action, "github_token", return_value="signed-jwt"), \
                 mock.patch.object(action.OPENER, "open", side_effect=OSError("transport")) as opening, \
                 mock.patch.object(action.time, "sleep") as sleep:
                with self.assertRaisesRegex(action.SafeProtocolError, "result_unconfirmed"):
                    action.submit_result()
            requests = [call.args[0] for call in opening.call_args_list]
            self.assertEqual(len(requests), 4)
            self.assertTrue(all(request.data == requests[0].data for request in requests))
            self.assertTrue(all(request.headers == requests[0].headers for request in requests))
            self.assertEqual([call.args for call in sleep.call_args_list],
                             [(1,), (2,), (4,)])

    def test_signed_result_rejects_world_readable_or_oversized_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "receipt.json"
            env = {
                **self.settings(),
                "RUNNER_TEMP": temp,
                "TASK_RESULT_FILE": str(result_path),
                "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example.test/oidc",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-secret",
            }
            invalid_cases = [(0o600, '{"x":"' + "a" * 5000 + '"}')]
            if os.name != "nt":
                invalid_cases.append((0o644, '{"status":"ok"}'))
            for mode, content in invalid_cases:
                result_path.write_text(content, encoding="utf-8")
                result_path.chmod(mode)
                with mock.patch.dict(os.environ, env, clear=True), \
                     mock.patch.object(action, "github_token") as token, \
                     mock.patch.object(action.OPENER, "open") as opening:
                    with self.assertRaises(action.SafeProtocolError):
                        action.submit_result()
                token.assert_not_called()
                opening.assert_not_called()

    def test_discovery_uses_claim_origin_and_rejects_invalid_responses(self):
        claim="https://example.test/github/action/claim"
        response=_MemoryReply({"audience":AUDIENCE})
        with mock.patch.object(action.OPENER,"open",return_value=response) as opening:
            self.assertEqual(REAL_DISCOVER_AUDIENCE(claim),AUDIENCE)
            self.assertEqual(opening.call_args.args[0].full_url,
                             "https://example.test/github/action/config")
            self.assertEqual(opening.call_args.args[0].get_header("User-agent"),
                             "lirtual-github-action-oidc-discovery/1.0")
            self.assertEqual(opening.call_args.kwargs["timeout"],10)
        for response in (_MemoryReply({"audience":"wrong"}),
                         _MemoryReply({"audience":AUDIENCE,"extra":1}),
                         _MemoryReply([AUDIENCE]),
                         _MemoryReply({"audience":"workflow-github-x"+"a"*300})):
            with mock.patch.object(action.OPENER,"open",return_value=response):
                with self.assertRaises(action.SafeProtocolError):
                    REAL_DISCOVER_AUDIENCE(claim)
        for unsafe in ("http://example.test/github/action/claim",
                       "https://evil@example.test/github/action/claim",
                       "https://example.test/github/action/claim?token=x"):
            with mock.patch.object(action.OPENER,"open") as opening:
                with self.assertRaises(action.SafeProtocolError):
                    REAL_DISCOVER_AUDIENCE(unsafe)
                opening.assert_not_called()
        with mock.patch.object(action.OPENER,"open",side_effect=ConnectionResetError("private")):
            with self.assertRaisesRegex(action.SafeProtocolError,"audience_discovery_unavailable"):
                REAL_DISCOVER_AUDIENCE(claim)

    def test_signed_claim_and_ready_are_separate_and_do_not_log_tokens(self):
        import io
        from contextlib import redirect_stdout

        issued = {"value": "SIGNED.JWT.DO-NOT-LOG"}
        visited = []

        class Reply:
            status = 200
            def __init__(self, body):
                self.body = io.BytesIO(json.dumps(body).encode("utf-8"))
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size=-1):
                return self.body.read(size)

        def open_request(req, timeout=0):
            self.assertTrue(timeout <= 20)
            visited.append(req)
            if len(visited) % 2:
                self.assertEqual(req.get_header("Authorization"), "Bearer ONLY-GITHUB-SECRET")
                self.assertIn("audience=workflow-github-action", req.full_url)
                return Reply(issued)
            self.assertEqual(req.get_header("Authorization"), "Bearer " + issued["value"])
            self.assertEqual(json.loads(req.data)["attemptId"], ATTEMPT)
            expected = "claimed" if len(visited) == 2 else "ready"
            return Reply({"result": expected})

        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "ONLY-GITHUB-SECRET"
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=open_request):
                out = io.StringIO()
                with redirect_stdout(out):
                    assert_status("claim")
                    assert_status("ready")
        self.assertTrue(visited[1].full_url.endswith("/github/action/claim"))
        self.assertTrue(visited[3].full_url.endswith("/github/action/ready"))
        self.assertNotIn(issued["value"], out.getvalue())
        self.assertNotIn("ONLY-GITHUB-SECRET", out.getvalue())


    def test_claim_retries_signed_pending_ack_but_does_not_retry_403(self):
        import urllib.error
        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        calls = []
        def respond(req, timeout=0):
            if "oidc.actions.example" in req.full_url:
                return _MemoryReply({"value": "fresh.jwt.for.test"})
            calls.append(req.full_url)
            if len(calls) < 3:
                raise urllib.error.HTTPError(req.full_url, 503, "pending", {}, None)
            return _MemoryReply({"result": "claimed"})
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=respond):
                with mock.patch.object(session.time, "sleep") as sleeper:
                    assert_status("claim")
                    self.assertEqual(sleeper.call_count, 2)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(url.endswith("/github/action/claim") for url in calls))

        denied = []
        def deny(req, timeout=0):
            if "oidc.actions.example" in req.full_url:
                return _MemoryReply({"value": "fresh.jwt.for.test"})
            denied.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 403, "forbidden", {}, None)
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=deny):
                with mock.patch.object(session.time, "sleep") as sleeper:
                    with self.assertRaises(ValueError):
                        assert_status("claim")
                    sleeper.assert_not_called()
        self.assertEqual(len(denied), 1)

    def test_claim_accepts_signed_already_claimed_after_lost_http_ack(self):
        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        calls = []
        def respond(req, timeout=0):
            if "oidc.actions.example" in req.full_url:
                return _MemoryReply({"value": "fresh.jwt.for.test"})
            calls.append(req.full_url)
            return _MemoryReply({"result": "already_claimed"})
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=respond):
                with mock.patch.object(session.time, "sleep") as sleeper:
                    assert_status("claim")
                    sleeper.assert_not_called()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith("/github/action/claim"))

    def test_lost_http_200_transport_retries_with_fresh_signed_identity(self):
        import http.client
        import io
        import urllib.error
        from contextlib import redirect_stdout

        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        for stage, failure, accepted in [
            ("claim", ConnectionResetError("HTTP 200 reply lost"), "already_claimed"),
            ("ready", http.client.IncompleteRead(b'{"result":', 8), "already_ready"),
            ("claim", _MemoryReply({"result": "already_claimed"}), "already_claimed"),
        ]:
            # The third fixture exercises an ordinary successful response.
            with self.subTest(stage=stage, failure=type(failure).__name__):
                issued = []
                calls = []
                outcomes = [failure, _MemoryReply({"result": accepted})]
                def respond(request, timeout=0):
                    if "oidc.actions.example" in request.full_url:
                        token = "signed-jwt-" + str(len(issued) + 1)
                        issued.append(token)
                        return _MemoryReply({"value": token})
                    calls.append(request.get_header("Authorization"))
                    outcome = outcomes.pop(0)
                    if isinstance(outcome, BaseException):
                        raise outcome
                    return outcome
                with mock.patch.dict(os.environ, settings, clear=True):
                    with mock.patch.object(action.OPENER, "open", side_effect=respond):
                        with mock.patch.object(session.time, "sleep") as sleep:
                            output = io.StringIO()
                            with redirect_stdout(output):
                                assert_status(stage)
                            expected = 1 if isinstance(failure, _MemoryReply) else 2
                            self.assertEqual(len(calls), expected)
                            self.assertEqual(sleep.call_count, expected - 1)
                            self.assertEqual(calls, ["Bearer " + token for token in issued])
                            self.assertNotIn("SECRET-NEVER-LOG", output.getvalue())

    def test_signed_protocol_uses_no_redirect_opener(self):
        # The opener must override urllib's default automatic redirect
        # handler, which otherwise may forward Bearer authentication.
        handlers = action.OPENER.handlers
        candidates = [h for h in handlers
                      if isinstance(h, session.urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(candidates), 1)
        self.assertIsNone(candidates[0].redirect_request(
            object(), None, 302, "Found", {}, "https://untrusted.example/"))

    def test_transport_retry_never_overrides_following_403(self):
        import urllib.error
        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        attempts = []
        def respond(request, timeout=0):
            if "oidc.actions.example" in request.full_url:
                return _MemoryReply({"value": "signed.jwt"})
            attempts.append(request.full_url)
            if len(attempts) == 1:
                raise ConnectionResetError("lost initial reply")
            raise urllib.error.HTTPError(request.full_url, 403, "denied", {}, None)
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=respond):
                with mock.patch.object(session.time, "sleep") as sleep:
                    with self.assertRaises(ValueError):
                        assert_status("claim")
                    self.assertEqual(sleep.call_count, 1)
        self.assertEqual(len(attempts), 2)

    def test_ready_retries_only_transient_503_with_fresh_oidc(self):
        import urllib.error
        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        attempts = []
        def respond(req, timeout=0):
            if "oidc.actions.example" in req.full_url:
                return _MemoryReply({"value": "fresh.jwt.for.test"})
            attempts.append(req.full_url)
            if len(attempts) < 3:
                raise urllib.error.HTTPError(req.full_url, 503, "temporary", {}, None)
            return _MemoryReply({"result": "ready"})
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=respond):
                with mock.patch.object(session.time, "sleep") as sleeper:
                    assert_status("ready")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleeper.call_count, 2)

    def test_ready_accepts_signed_idempotent_replay_after_lost_response(self):
        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        calls = []
        def respond(req, timeout=0):
            if "oidc.actions.example" in req.full_url:
                return _MemoryReply({"value": "fresh.jwt.for.test"})
            calls.append(req.full_url)
            return _MemoryReply({"result": "already_ready"})
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=respond):
                with mock.patch.object(session.time, "sleep") as sleeper:
                    assert_status("ready")
                    sleeper.assert_not_called()
                    self.assertEqual(len(calls), 1)

    def test_signed_ready_never_retries_authorization_denial(self):
        import urllib.error
        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        calls = []
        def respond(req, timeout=0):
            if "oidc.actions.example" in req.full_url:
                return _MemoryReply({"value": "fresh.jwt.for.test"})
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 403, "forbidden", {}, None)
        with mock.patch.dict(os.environ, settings, clear=True):
            with mock.patch.object(action.OPENER, "open", side_effect=respond):
                with mock.patch.object(session.time, "sleep") as sleeper:
                    with self.assertRaises(ValueError):
                        assert_status("ready")
        self.assertEqual(len(calls), 1)
        sleeper.assert_not_called()

    def test_claim_failure_diagnostics_expose_only_safe_stage_and_code(self):
        import io
        import urllib.error
        from contextlib import redirect_stderr

        settings = self.settings()
        settings["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://oidc.actions.example/token?sensitive_url_value=PRIVATE"
        settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "SECRET-NEVER-LOG"
        tests = (
            ("oidc_401", "oidc_request_http_401"),
            ("claim_403", "claim_request_http_403"),
            ("oidc_network_error", "oidc_request_ConnectionResetError"),
        )
        for kind, expected in tests:
            with self.subTest(kind=kind):
                requested = []
                def respond(req, timeout=0):
                    requested.append(req.full_url)
                    if "oidc.actions.example" in req.full_url:
                        if kind == "oidc_401":
                            raise urllib.error.HTTPError(req.full_url, 401, "SECRET-NEVER-LOG", {}, None)
                        if kind == "oidc_network_error":
                            raise ConnectionResetError("SECRET-NEVER-LOG " + req.full_url)
                        return _MemoryReply({"value": "SIGNED.JWT.PRIVATE"})
                    raise urllib.error.HTTPError(req.full_url, 403, "SIGNED.JWT.PRIVATE", {}, None)

                output = io.StringIO()
                with mock.patch.dict(os.environ, settings, clear=True):
                    with mock.patch.object(action.OPENER, "open", side_effect=respond):
                        with mock.patch.object(session.sys, "argv", ["github_action.py", "claim"]):
                            with redirect_stderr(output), self.assertRaises(SystemExit) as exit_status:
                                action.main()
                self.assertEqual(exit_status.exception.code, 1)
                self.assertIn(expected, output.getvalue())
                self.assertNotIn("SECRET-NEVER-LOG", output.getvalue())
                self.assertNotIn("SIGNED.JWT.PRIVATE", output.getvalue())
                self.assertNotIn("oidc.actions.example", output.getvalue())
                self.assertNotIn("https://", output.getvalue())
                self.assertEqual(len(requested), 2 if kind == "claim_403" else 1)

    def test_ubuntu_start_validates_idle_setting_before_claim(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "session-action-start").write_text("1000", encoding="ascii")
            with mock.patch.object(session.time, "time", return_value=1000), \
                 mock.patch.object(session.sys, "path", [str(PATH.parent), *session.sys.path]):
                for value in ("0", "301", "", "invalid"):
                    with self.subTest(value=value), mock.patch.dict(os.environ, {
                        "RUNNER_TEMP": root, "DURATION_MINUTES": "300",
                        "GITHUB_WORKFLOW": "ubuntu", "SESSION_IDLE_MINUTES": value
                    }, clear=True), self.assertRaises(ValueError):
                        session.start()
                with mock.patch.dict(os.environ, {
                    "RUNNER_TEMP": root, "DURATION_MINUTES": "300",
                    "GITHUB_WORKFLOW": "windows", "SESSION_IDLE_MINUTES": "invalid"
                }, clear=True):
                    session.start()  # Windows does not enable the Ubuntu idle policy.

    def test_start_rejects_invalid_repo_duration_before_claim_or_service(self):
        import time
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "session-action-start").write_text(str(int(time.time())), encoding="ascii")
            for duration in ("0", "301", "-2", "1.5", "five", "", " 300", "00301"):
                with self.subTest(duration=duration), mock.patch.dict(
                    os.environ, {"RUNNER_TEMP": root, "DURATION_MINUTES": duration}, clear=True
                ), self.assertRaises(ValueError):
                    session.start()
            for duration in ("1", "299", "300"):
                with self.subTest(duration=duration), mock.patch.dict(
                    os.environ, {"RUNNER_TEMP": root, "DURATION_MINUTES": duration}, clear=True
                ):
                    session.start()

    def test_only_verified_ubuntu_profile_readers_accept_valid_selection(self):
        for mode, choice, allowed in [
            ("session-ubuntu", "Profile 1", True), ("session-ubuntu", "Default", True),
            ("sa-321-a1", "", True), ("sa-321-a1", "Profile 1", True),
            ("sa-312-a1", "Profile 1", False), ("sa-temporary", "Profile 1", False),
            ("session-ubuntu", "Profile 0", False), ("session-ubuntu", "Profile 1\n", False),
        ]:
            with self.subTest(mode=mode, choice=choice), mock.patch.dict(os.environ, {
                "GITHUB_WORKFLOW": "ubuntu", "DURATION_MINUTES": "5",
                "SESSION_TAILSCALE_HOSTNAME": mode, "SESSION_BROWSER_PROFILE_DIRECTORY": choice,
                "GITHUB_RUN_ID": "321", "GITHUB_RUN_ATTEMPT": "1",
            }, clear=True), mock.patch.object(session, "recorded_start", return_value=1000):
                if allowed:
                    session.start()
                else:
                    with self.assertRaisesRegex(ValueError, "invalid_ubuntu_profile_directory"):
                        session.start()

    def test_requested_normal_ubuntu_stop_never_seals_a_profile(self):
        import sys
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "output"
            output.touch()
            fake_idle = mock.Mock()
            fake_idle.hold_until.return_value = "requested"
            with mock.patch.dict(os.environ, {
                "GITHUB_WORKFLOW": "ubuntu", "DURATION_MINUTES": "5",
                "RUNNER_TEMP": root, "GITHUB_OUTPUT": str(output)}, clear=True), \
                mock.patch.dict(sys.modules, {"session_idle": fake_idle}), \
                mock.patch.object(action, "reviewed_runner", return_value=True), \
                mock.patch.object(session, "recorded_start", return_value=1000), \
                mock.patch.object(session, "ready_timestamp", return_value=1001):
                session.hold()
            fake_idle.hold_until.assert_called_once_with(1300, 1001000)
            fake_idle.exchange.assert_not_called()
            self.assertEqual(output.read_text(), "")

    def test_hold_rejects_bad_duration_and_does_not_extend_clock(self):
        with tempfile.TemporaryDirectory() as root:
            started = Path(root) / "session-action-start"
            started.write_text("1000", encoding="ascii")
            for duration in ["0", "301", "-3", "1e3", "abc", ""]:
                env = {"RUNNER_TEMP": root, "DURATION_MINUTES": duration}
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.subTest(duration=duration), self.assertRaises(ValueError):
                        session.hold()
            with mock.patch.dict(os.environ, {"RUNNER_TEMP": root, "DURATION_MINUTES": "1"}, clear=True):
                with mock.patch.object(session.time, "time", return_value=1061), mock.patch.object(
                    session.time, "sleep"
                ) as sleep:
                    session.hold()
                    sleep.assert_not_called()

    def test_start_requires_first_step_timestamp_and_cannot_extend_it(self):
        with tempfile.TemporaryDirectory() as root:
            marker = Path(root) / "session-action-start"
            with mock.patch.dict(os.environ, {"RUNNER_TEMP": root, "DURATION_MINUTES": "300"}, clear=True):
                with mock.patch.object(session.time, "time", return_value=1234):
                    with self.assertRaises(ValueError):
                        session.start()  # No marker means checkout/setup cannot extend lifetime.
                    marker.write_text("1200", encoding="ascii")
                    session.start()
                    session.start()  # Retry validates, never resets the timestamp.
                    self.assertEqual(marker.read_text(), "1200")
                    with mock.patch.object(session.time, "time", return_value=1200 + 300 * 60 + 1):
                        with mock.patch.dict(os.environ, {"DURATION_MINUTES": "300"}, clear=False):
                            with mock.patch.object(session.time, "sleep") as sleeper:
                                session.hold()
                                sleeper.assert_not_called()
                marker.write_text(str(1234 + 361 * 60), encoding="ascii")
                with mock.patch.object(session.time, "time", return_value=1234):
                    with self.assertRaises(ValueError):
                        session.start()


    def test_signed_ready_reports_the_same_fixed_deadline_as_hold(self):
        with tempfile.TemporaryDirectory() as path:
            for workflow in ("ubuntu", "windows", "code-server", "chrome"):
                env = self.settings()
                env.update({"RUNNER_TEMP": path, "GITHUB_REPOSITORY": "example/renamed-session-repo",
                            "GITHUB_WORKFLOW": workflow, "DURATION_MINUTES": "7"})
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(session, "recorded_start", return_value=1000):
                    self.assertEqual(session.signed_status_payload(ATTEMPT, "ready"),
                                     {"attemptId": ATTEMPT, "durationMinutes": 7, "deadlineAt": 1420000})
                    self.assertEqual(session.signed_status_payload(ATTEMPT, "claim"),
                                     {"attemptId": ATTEMPT})
                    os.environ["DURATION_MINUTES"] = "301"
                    with self.assertRaises(ValueError):
                        session.signed_status_payload(ATTEMPT, "ready")
            env = self.settings()
            env.update({"RUNNER_TEMP": path, "GITHUB_REPOSITORY": "another-owner/another-name",
                        "GITHUB_WORKFLOW": "openlist", "DURATION_MINUTES": "8"})
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(session, "recorded_start", return_value=1000):
                self.assertEqual(session.signed_status_payload(ATTEMPT, "ready"),
                                 {"attemptId": ATTEMPT, "deadlineAt": 1480000})

    @unittest.skipUnless(os.name == "posix", "Web Session private POSIX files")
    def test_signed_ready_attaches_only_the_verified_fixed_web_url(self):
        with tempfile.TemporaryDirectory() as path:
            settings = self.settings()
            settings["RUNNER_TEMP"] = path
            settings["GITHUB_WORKFLOW"] = "chrome"
            settings["DURATION_MINUTES"] = "7"
            credentials = Path(path)/"session-tunnel-credentials"
            credentials.mkdir(mode=0o700)
            url = "https://chrome.sessions.example.invalid"
            for name,value in (("origin",url),("token","fixture")):
                file=credentials/name;file.write_text(value+"\n");file.chmod(0o600)
            locator = Path(path) / "session-tunnel-url"
            with mock.patch.dict(os.environ, settings, clear=True), mock.patch.object(session,"recorded_start",return_value=1000):
                self.assertEqual(session.signed_status_payload(ATTEMPT, "claim"),
                                 {"attemptId": ATTEMPT})
                self.assertEqual(session.signed_status_payload(ATTEMPT, "ready"),
                                 {"attemptId": ATTEMPT, "durationMinutes": 7, "deadlineAt": 1420000})
                locator.write_text(url + "\n", encoding="ascii")
                self.assertEqual(session.signed_status_payload(ATTEMPT, "ready"),
                                 {"attemptId": ATTEMPT, "durationMinutes": 7, "deadlineAt": 1420000, "sessionUrl": url})
                self.assertEqual(session.signed_status_payload(ATTEMPT, "claim"),
                                 {"attemptId": ATTEMPT})
                for invalid in ["https://code-server.sessions.example.invalid","https://chrome.other.example.invalid","http://example.trycloudflare.com",
                                "https://example.trycloudflare.com.evil.org",
                                "https://example.trycloudflare.com/?token=bad",
                                "https://127.0.0.1/"]:
                    locator.write_text(invalid, encoding="ascii")
                    with self.subTest(value=invalid), self.assertRaises(ValueError):
                        session.signed_status_payload(ATTEMPT, "ready")
                locator.unlink()
                locator.symlink_to(Path(path) / "missing-file")
                with self.assertRaises(ValueError):
                    session.signed_status_payload(ATTEMPT, "ready")



class SessionRuntimeDataTests(unittest.TestCase):
    def settings(self, root):
        return {
            "ATTEMPT_ID": ATTEMPT,
            "DISPATCH_ID": DISPATCH,
            "CAPABILITY_ID": "github.action",
            "WORKFLOW_ACTION_CLAIM_URL": "https://example.test/github/action/claim",
            "RUNNER_TEMP": root,
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.test/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "SECRET-JWT-ISSUE",
        }

if __name__ == "__main__":
    unittest.main()
