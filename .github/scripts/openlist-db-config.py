#!/usr/bin/env python3
"""Generate a private PostgreSQL configuration for the pinned OpenList runtime."""
import json
import os
import re
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit


def parse_postgres_uri(raw: str) -> dict:
    if not raw or len(raw) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("invalid URI")
    u = urlsplit(raw)
    if u.scheme not in ("postgres", "postgresql") or not u.hostname or u.fragment or u.username is None or u.password is None:
        raise ValueError("invalid PostgreSQL URI")
    host = u.hostname
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", host) or host.split(".")[0].endswith("-pooler"):
        raise ValueError("invalid direct host")
    port = u.port if u.port is not None else 5432
    user, password, name = (unquote(v, encoding="utf-8", errors="strict") for v in (u.username, u.password, u.path[1:]))
    if not (1 <= port <= 65535 and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", user)
            and re.fullmatch(r"[A-Za-z0-9_]{1,64}", name) and 0 < len(password) <= 4096
            and all(32 <= ord(c) != 127 for c in password)):
        raise ValueError("invalid PostgreSQL account or database")
    options = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True)
    allowed = {"sslmode": {"require", "verify-full"}, "sslrootcert": {"system"},
               "channel_binding": {"require"}, "connect_timeout": {"8"}}
    if len(dict(options)) != len(options) or any(k not in allowed or v not in allowed[k] for k, v in options):
        raise ValueError("unsupported connection option")
    # A supplied require URI is always strengthened to full identity verification.
    query = urlencode({"sslmode": "verify-full", "sslrootcert": "system",
                       "channel_binding": "require", "connect_timeout": "8", "search_path": "public"})
    dsn = f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{name}?{query}"
    return {"type": "postgres", "host": host, "port": port, "user": user,
            "password": password, "name": name, "db_file": "", "table_prefix": "x_",
            "ssl_mode": "verify-full", "dsn": dsn}


def main() -> int:
    try:
        if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--task-runtime"):
            raise ValueError("invalid arguments")
        temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        output = Path(sys.argv[1])
        directory = temp / "openlist-data"
        if (output.name != "config.json" or output.parent.resolve() != directory or
                not directory.is_dir() or directory.is_symlink()):
            raise ValueError("invalid output")
        config = {
            "force": True, "jwt_secret": secrets.token_hex(32),
            "database": parse_postgres_uri(os.environ.get("OPENLIST_DATABASE_URI", "")),
            "scheme": {"address": "0.0.0.0", "http_port": 5244, "https_port": -1, "force_https": False},
            "temp_dir": "/opt/openlist/data/temp", "bleve_dir": "/tmp/openlist-bleve",
            "log": {"enable": False}
        }
        if len(sys.argv) == 3:
            # The pinned OpenList reads JSON over its defaults; force=true
            # deliberately prevents environment overrides.
            config["tasks"] = {
                "download": {"max_retry": 0, "task_persistant": False},
                "copy": {"max_retry": 0, "task_persistant": False},
                "transfer": {"max_retry": 0, "task_persistant": False},
                "allow_retry_canceled": False,
            }
        fd = os.open(str(output), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(config, handle, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            output.unlink(missing_ok=True)
            raise
        return 0
    except (OSError, ValueError, KeyError, IndexError):
        print("OpenList PostgreSQL URI configuration is invalid or unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
