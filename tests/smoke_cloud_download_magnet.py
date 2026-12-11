#!/usr/bin/env python3
"""Real native Magnet fixture for the disposable OpenList PostgreSQL smoke."""
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import cloud_download as cloud
import openlist_transfer as transfer

IMAGE = "openlistteam/openlist@sha256:3d6df7eac92fd35909672fb2acab1db17e8d66bcb13abfdc12ad479de2928b41"
FILES = {"a.txt": b"synthetic magnet A\n", "nested/b.txt": b"synthetic magnet B\n"}


def bencode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, list):
        return b"l" + b"".join(map(bencode, value)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, timeout=30).stdout.strip()


def rpc(container, port, method, params):
    request = json.dumps({"jsonrpc": "2.0", "id": "fixture", "method": "aria2." + method, "params": params})
    result = json.loads(docker("exec", container, "wget", "-qO-", "--header=Content-Type: application/json",
                               "--post-data=" + request, f"http://127.0.0.1:{port}/jsonrpc"))
    assert "error" not in result, method
    return result["result"]


def main():
    tag = uuid.uuid4().hex[:12]
    network, seed = "spec217-magnet-" + tag, "spec217-seed-" + tag
    server = None
    connected = created = started = False
    peer = None
    requests = 0

    class Tracker(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal requests
            requests += 1
            body = bencode({b"interval": 10, b"complete": 1, b"incomplete": 0,
                            b"peers": socket.inet_aton(peer) + struct.pack("!H", 6881) if peer else b""})
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
        root = Path(directory)
        try:
            for name, body in FILES.items():
                file = root / "bundle" / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(body)
            docker("network", "create", "--internal", network)
            created = True
            gateway = json.loads(docker("network", "inspect", network))[0]["IPAM"]["Config"][0]["Gateway"]
            server = http.server.ThreadingHTTPServer((gateway, 0), Tracker)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            tracker = f"http://{gateway}:{server.server_address[1]}/announce"
            info = {b"name": b"bundle", b"piece length": 16384,
                    b"pieces": hashlib.sha1(b"".join(FILES.values())).digest(),
                    b"files": [{b"length": len(body), b"path": [p.encode() for p in name.split("/")]}
                               for name, body in FILES.items()]}
            infohash = hashlib.sha1(bencode(info)).hexdigest()
            (root / "bundle.torrent").write_bytes(bencode({b"announce": tracker.encode(), b"info": info}))
            docker("run", "-d", "--rm", "--name", seed, "--network", network,
                   "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{root}:/seed",
                   "--entrypoint", "aria2c", IMAGE, "--no-conf", "--enable-rpc=true",
                   "--rpc-listen-port=6801", "--check-integrity=true", "--enable-dht=false",
                   "--bt-enable-lpd=false", "--listen-port=6881", "--seed-time=360",
                   "--seed-ratio=100", "--dir=/seed", "/seed/bundle.torrent")
            started = True
            peer = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", seed)
            for _ in range(30):
                try:
                    if rpc(seed, 6801, "tellActive", [["gid", "status", "infoHash"]]):
                        break
                except Exception:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError("fixture seeder unavailable")
            docker("network", "connect", network, "session-openlist")
            connected = True
            rpc("session-openlist", 6800, "changeGlobalOption",
                [{"enable-dht": "false", "bt-enable-lpd": "false", "bt-tracker": ""}])
            # Only the disposable fixture's login is repeated; the production
            # Task still consumes the original private token from startup.
            api = cloud.OpenListAPI("")
            token = api.call("/api/auth/login", method="POST", payload={
                "username": "admin", "password": os.environ["SESSION_SERVICE_PASSWORD"]})["token"]
            api = cloud.OpenListAPI(token)
            magnet = "magnet:?" + urllib.parse.urlencode({"xt": "urn:btih:" + infohash, "dn": "bundle", "tr": tracker})
            attempt = str(uuid.uuid4())
            receipt_file = Path(os.environ["RUNNER_TEMP"]) / "cloud-download-result.json"
            receipt_file.unlink(missing_ok=True)  # previous disposable HTTP result
            receipt = cloud.CloudReceipt(attempt)
            cloud.OPERATION_BUDGET = 90
            transfer.POLL_INTERVAL = 1
            try:
                cloud.run_download(api, (attempt, [magnet], "/ci-target", "aria2"), receipt)
            except cloud.TransferError:
                print("SYNTHETIC TRANSFER RECORDS", json.dumps(cloud.tasks(api, "offline_download_transfer")), flush=True)
                local = Path(os.environ["RUNNER_TEMP"]) / "openlist-data/temp/aria2"
                print("SYNTHETIC LOCAL TREE", sorted(str(p.relative_to(local)) for p in local.rglob("*")), flush=True)
                raise
            assert receipt.value["status"] == "succeeded", receipt.value
            assert receipt.value["cleaned_urls"] == 1
            assert requests > 0
            assert receipt.value["verified_files"] == len(FILES)
            target = Path(os.environ["RUNNER_TEMP"]) / "openlist-data/ci-target/bundle"
            assert {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()} == set(FILES)
            for name, body in FILES.items():
                assert (target / name).read_bytes() == body
            assert not (target.parent / ("_cloud-download-" + attempt)).exists()
            assert not (target.parent / "bundle.aria2").exists()
            print("REAL_MAGNET_TREE_AND_CLEANUP=PASS files=2")
            # Use the same native fixture and HTTP server to independently
            # verify reuse, collision preservation and no cleanup on failure.
            fixture_url = f"http://{os.environ['CI_HTTP_GATEWAY']}:18097/one.txt"
            final = target.parent / "one.txt"
            original = final.read_bytes()
            for conflicting in (False, True):
                if conflicting:
                    final.write_bytes(b"pre-existing different bytes")
                expected = final.read_bytes()
                attempt = str(uuid.uuid4())
                receipt_file.unlink()
                receipt = cloud.CloudReceipt(attempt)
                staging = target.parent / ("_cloud-download-" + attempt)
                if conflicting:
                    try:
                        cloud.run_download(api, (attempt, [fixture_url], "/ci-target", "aria2"), receipt)
                    except cloud.TransferError as exc:
                        assert exc.reason in ("size_mismatch", "content_hash_mismatch"), exc.reason
                    else:
                        raise AssertionError("conflicting file incorrectly accepted")
                    assert (staging / "1/one.txt").read_bytes() == original
                    assert receipt.value["cleaned_urls"] == 0
                else:
                    before = {t["id"] for t in cloud.tasks(api, "copy")}
                    cloud.run_download(api, (attempt, [fixture_url], "/ci-target", "aria2"), receipt)
                    assert receipt.value["status"] == "succeeded"
                    assert not staging.exists()
                    assert {t["id"] for t in cloud.tasks(api, "copy")} == before
                assert final.read_bytes() == expected
            print("REAL_IDENTICAL_REUSE_AND_CONFLICT_PRESERVATION=PASS")
        finally:
            if connected:
                docker("network", "disconnect", network, "session-openlist", check=False)
            if started:
                docker("rm", "-f", seed, check=False)
            if server:
                server.shutdown()
                server.server_close()
            if created:
                docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
