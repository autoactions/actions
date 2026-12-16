#!/usr/bin/env python3
"""GitHub Action Runner identity and signed Claim/Result transport; Python standard library only.

Never print GitHub identity tokens or response bodies. The Workflow MCP
verifies signed OIDC identity and the immutable GitHub physical Run before
accepting signed protocol messages.
"""
import json
import http.client
import urllib.error
import os
import pathlib
import re
import stat
import sys
import time
import urllib.parse
import urllib.request

UUID = re.compile(r"^[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$", re.I)
AUDIENCE = re.compile(r"^workflow-github-[a-z0-9:-]{4,120}$")


class SafeProtocolError(ValueError):
    """Whitelisted diagnostic text only; never include transport inputs."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward GitHub's short-lived Bearer JWT or accept a fake success
    # body from a redirected endpoint.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(_NoRedirect())


def discover_audience(claim):
    # Use the exact trusted Claim origin; discovery cannot redirect to another host.
    target = urllib.parse.urlsplit(claim)
    if not (target.scheme == "https" and target.hostname and target.username is None
            and target.password is None and target.path == "/github/action/claim"
            and not target.query and not target.fragment):
        raise SafeProtocolError("configuration_invalid")
    request = urllib.request.Request(claim[:-len("/claim")] + "/config", method="GET",
                                     headers={"User-Agent":"lirtual-github-action-oidc-discovery/1.0"})
    try:
        with OPENER.open(request, timeout=10) as response:
            if response.status != 200:
                raise ValueError("unexpected status")
            raw = response.read(257)
        if len(raw) > 256:
            raise ValueError("unexpected length")
        data = json.loads(raw)
        audience = data.get("audience") if type(data) is dict and set(data) == {"audience"} else None
        if not isinstance(audience, str) or not AUDIENCE.fullmatch(audience):
            raise ValueError("invalid audience")
        return audience
    except urllib.error.HTTPError as failure:
        failure.close()
        raise SafeProtocolError("audience_discovery_unavailable") from None
    except Exception:
        # Avoid reflecting HTTP bodies, endpoint addresses or response exceptions.
        raise SafeProtocolError("audience_discovery_unavailable") from None


def configuration():
    attempt = os.getenv("ATTEMPT_ID", "")
    dispatch = os.getenv("DISPATCH_ID", "")
    capability = os.getenv("CAPABILITY_ID", "")
    claim = os.getenv("WORKFLOW_ACTION_CLAIM_URL", "")
    target = urllib.parse.urlsplit(claim)
    if not (UUID.fullmatch(attempt) and UUID.fullmatch(dispatch)
            and capability == "github.action"
            and target.scheme == "https" and target.hostname
            and target.username is None and target.password is None
            and target.path == "/github/action/claim" and not target.query
            and not target.fragment):
        raise SafeProtocolError("configuration_invalid")
    return attempt, discover_audience(claim), claim


def github_token(audience):
    url = os.getenv("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    secret = os.getenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    target = urllib.parse.urlsplit(url)
    if target.scheme != "https" or not target.hostname or not secret:
        raise SafeProtocolError("oidc_credentials_unavailable")
    separator = "&" if "?" in url else "?"
    request = urllib.request.Request(
        url + separator + urllib.parse.urlencode({"audience": audience}),
        headers={"Authorization": "Bearer " + secret},
    )
    try:
        with OPENER.open(request, timeout=15) as response:
            data = json.load(response)
    except urllib.error.HTTPError as failure:
        code = failure.code
        failure.close()
        raise SafeProtocolError("oidc_request_http_" + str(code)) from None
    except Exception as failure:
        # Never print an exception message: it may contain an OIDC URL or token.
        raise SafeProtocolError("oidc_request_" + type(failure).__name__) from None
    jwt = data.get("value")
    if not isinstance(jwt, str) or not jwt:
        raise SafeProtocolError("oidc_token_missing")
    return jwt


def reviewed_runner(workflow="ubuntu"):
    return (os.getenv("GITHUB_ACTIONS") == "true"
            and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.getenv("GITHUB_WORKFLOW") == workflow
            and os.getenv("ATTEMPT_ID")
            and os.getenv("GITHUB_RUN_ID", "").isdecimal()
            and os.getenv("GITHUB_RUN_ATTEMPT", "").isdecimal())


def assert_status(stage, ready_payload=None):
    if stage not in ("claim", "ready") or (stage == "ready" and ready_payload is None):
        raise ValueError("invalid protocol operation")
    attempt, audience, claim = configuration()
    url = claim if stage == "claim" else claim[:-len("/claim")] + "/ready"
    expected = "claimed" if stage == "claim" else "ready"
    # Retry only transient 503 or an ambiguous POST transport/response loss.
    # The Worker independently re-verifies the same physical signed owner
    # before returning already_claimed / already_ready. HTTP 403 fails closed.
    attempts = 12  # Claim waits for D1 dispatch ACK; Ready waits for physical status.
    for retry in range(attempts):
        jwt = github_token(audience)
        request = urllib.request.Request(
            url, method="POST",
            data=json.dumps(ready_payload(attempt, stage) if stage == "ready" else {"attemptId": attempt}).encode("utf-8"),
            headers={"Authorization": "Bearer " + jwt, "Content-Type": "application/json"},
        )
        try:
            with OPENER.open(request, timeout=20) as response:
                result = json.load(response)
                # HTTP response may be lost after D1 already committed Ready.
                # An immutable GitHub OIDC identity and physical owner are still
                # reverified by the Worker before it returns already_ready.
                allowed = {expected, "already_ready" if stage == "ready" else "already_claimed"}
                if response.status != 200 or result not in tuple({"result": value} for value in allowed):
                    raise ValueError("signed " + stage + " not accepted")
            print("Signed GitHub Action " + stage + " acknowledged")
            return
        except urllib.error.HTTPError as failure:
            code = failure.code
            failure.close()
            if code != 503:
                raise SafeProtocolError(stage + "_request_http_" + str(code)) from None
        except (OSError, http.client.IncompleteRead, json.JSONDecodeError):
            # The server may already have committed its D1 CAS before the
            # connection broke or the HTTP 200 JSON body was truncated.
            # A replay is harmless only because the Worker requires the same
            # signed physical owner and checks cancellation/terminal fences.
            pass
        if retry == attempts - 1:
            raise ValueError("signed " + stage + " unavailable")
        time.sleep(5)
    raise ValueError("signed " + stage + " unavailable")



# A reviewed Task gets one bounded snapshot, outside dispatch, outputs and logs.
# The private file stays in the hosted job's temporary directory until cleanup.
def task_configuration_path():
    return pathlib.Path(os.environ["RUNNER_TEMP"]) / "workflow-task-configuration.json"


def fetch_task_configuration():
    attempt, audience, claim = configuration()
    path = task_configuration_path()
    if path.exists() or path.is_symlink():
        raise SafeProtocolError("configuration_snapshot_exists")
    jwt = github_token(audience)
    request = urllib.request.Request(
        claim[:-len("/claim")] + "/configuration", method="POST",
        data=json.dumps({"attemptId": attempt}).encode("utf-8"),
        headers={"Authorization": "Bearer " + jwt, "Content-Type": "application/json"},
    )
    try:
        with OPENER.open(request, timeout=30) as response:
            raw = response.read(512 * 1024 + 1)
            if response.status != 200 or len(raw) > 512 * 1024:
                raise ValueError()
        data = json.loads(raw)
        if type(data) is not dict or set(data) != {"result", "values"} or data["result"] != "configuration":
            raise ValueError()
        values = data["values"]
        if type(values) is not dict or not values or len(values) > 32 or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", k) or not isinstance(v, str)
            for k, v in values.items()
        ):
            raise ValueError()
    except urllib.error.HTTPError as failure:
        code = failure.code
        failure.close()
        raise SafeProtocolError("configuration_request_http_" + str(code)) from None
    except Exception:
        raise SafeProtocolError("configuration_unavailable") from None
    # Exclusive creation avoids overwriting the snapshot used by an active task.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(values, stream, ensure_ascii=False)
        except Exception:
            path.unlink(missing_ok=True)
            raise
    except Exception:
        raise SafeProtocolError("configuration_snapshot_write_failed") from None


def task_configuration_values():
    path = task_configuration_path()
    try:
        with path.open("r", encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError()
            raw = stream.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            raise ValueError()
        values = json.loads(raw)
        if type(values) is not dict:
            raise ValueError()
        return values
    except Exception:
        raise SafeProtocolError("configuration_snapshot_unavailable") from None


def submit_result():
    """Submit one bounded, signed Task receipt with idempotent transport recovery."""
    attempt, audience, claim = configuration()
    path = pathlib.Path(os.environ.get("TASK_RESULT_FILE", ""))
    temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    if path.parent.resolve() != temp or path.is_symlink():
        raise SafeProtocolError("result_file_invalid")
    st = path.lstat()
    current_uid = getattr(os, "getuid", None)
    owner_matches = current_uid is None or getattr(st, "st_uid", None) == current_uid()
    private_mode = os.name == "nt" or stat.S_IMODE(st.st_mode) == 0o600
    if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and owner_matches
            and private_mode and st.st_size <= 4096):
        raise SafeProtocolError("result_file_invalid")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raise SafeProtocolError("result_file_invalid") from None
    if type(result) is not dict:
        raise SafeProtocolError("result_shape_invalid")
    payload = json.dumps({"attemptId": attempt, "result": result},
                         separators=(",", ":")).encode("utf-8")
    if len(payload) > 4096:
        raise SafeProtocolError("result_too_large")
    jwt = github_token(audience)
    url = claim[:-len("/claim")] + "/result"
    # The Worker stores one immutable receipt per Attempt. It acknowledges an
    # identical replay as already_recorded and rejects a conflicting payload.
    # Reuse the exact signed identity and bytes after an ambiguous POST; never
    # repeat the external Task itself.
    for retry in range(4):
        request = urllib.request.Request(
            url, data=payload, method="POST",
            headers={"Authorization": "Bearer " + jwt,
                     "Content-Type": "application/json"},
        )
        try:
            with OPENER.open(request, timeout=20) as response:
                accepted = json.load(response)
                if response.status != 200 or type(accepted) is not dict or accepted.get("result") not in (
                        "recorded", "already_recorded"):
                    raise SafeProtocolError("result_refused")
            print("Signed bounded Task result submitted")
            return
        except urllib.error.HTTPError as failure:
            code = failure.code
            failure.close()
            if not 500 <= code < 600:
                raise SafeProtocolError("result_http_" + str(code)) from None
        except (OSError, http.client.HTTPException, urllib.error.URLError,
                json.JSONDecodeError, UnicodeDecodeError):
            # The Worker may have committed the receipt before the response was
            # lost. A byte-identical replay is safe under its unique Attempt key.
            pass
        if retry < 3:
            time.sleep(1 << retry)
    raise SafeProtocolError("result_unconfirmed")


def main():
    mode = sys.argv[1] if len(sys.argv) == 2 else "invalid"
    try:
        if mode == "claim":
            assert_status(mode)
        elif mode == "configuration":
            fetch_task_configuration()
        elif mode == "result":
            submit_result()
        else:
            raise ValueError("invalid operation")
    except SafeProtocolError as failure:
        print("GitHub Action protocol step failed: " + mode +
              " (" + str(failure) + ")", file=sys.stderr)
        raise SystemExit(1)
    except Exception:
        print("GitHub Action protocol step failed: " +
              ("invalid" if mode not in ("claim", "result", "configuration") else mode), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
