"""Report only fixed categories and numeric candidates, never raw Tunnel logs."""
import os, re
from pathlib import Path
log = Path(os.environ["RUNNER_TEMP"]) / "session-tunnel.log"
if not log.is_file():
    print("Quick Tunnel diagnostic: no process log")
    raise SystemExit(0)
lines = log.read_text(errors="replace").splitlines()
errors = [line for line in lines if re.search(r"\b(ERR|ERROR|FTL|FATAL)\b|failed|error|panic", line, re.I)]
for line in errors[-12:]:
    # Restrict diagnostics to error categories and HTTP/status candidates.
    categories = [name for name, pattern in [
        ("rate_limit", r"rate.limit|too many requests|\b429\b"),
        ("dns", r"no such host|lookup|dns"),
        ("network", r"connection refused|connection reset|unreachable|dial tcp"),
        ("timeout", r"timed? ?out|deadline exceeded"),
        ("tls", r"x509|certificate|handshake|tls"),
        ("provider_response", r"failed to request|quick tunnel|unexpected status|bad gateway"),
        ("unsupported_option", r"flag provided|unknown flag|not defined"),
        ("parse_error", r"invalid character|cannot unmarshal|unexpected end of json"),
    ] if re.search(pattern, line, re.I)]
    codes = sorted(set(re.findall(r"\b(?:4\d\d|5\d\d)\b", line)))
    if categories or codes:
        print("Quick Tunnel diagnostic:", ",".join(categories) or "unclassified", "HTTP/status candidates:", ",".join(codes) or "none")
print("Quick Tunnel log lines:", len(lines), "error lines:", len(errors))
