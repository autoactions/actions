"""Close only Chrome owned by this dedicated container through local CDP."""
CDP = r"""
import json, os, re, socket, stat, sys
from pathlib import Path
from websockets.sync.client import connect

profile = Path("/profile")
hostname, pid = os.readlink(profile / "SingletonLock").rsplit("-", 1)
if hostname != socket.gethostname() or not pid.isdecimal():
    raise ValueError("Chrome Session lock owner not confirmed")
proc = Path("/proc") / pid
if (proc.stat().st_uid != os.getuid()
        or (proc / "exe").readlink() != Path("/opt/google/chrome/chrome")
        or b"--user-data-dir=/profile" not in (proc / "cmdline").read_bytes().replace(b"\0", b" ").split()):
    raise ValueError("Chrome Session process ownership not confirmed")
portfile = profile / "DevToolsActivePort"
info = portfile.lstat()
if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 128:
    raise ValueError("invalid Chrome Session port evidence")
port, path = portfile.read_text().splitlines()
if (not port.isdecimal() or not 0 < int(port) < 65536
        or not re.fullmatch(r"/devtools/browser/[0-9a-f-]{36}", path)):
    raise ValueError("invalid Chrome Session endpoint")
inodes = []
for filename in ("/proc/net/tcp", "/proc/net/tcp6"):
    for row in Path(filename).read_text().splitlines()[1:]:
        fields = row.split()
        address, number = fields[1].split(":")
        if fields[3] == "0A" and int(number, 16) == int(port):
            if filename != "/proc/net/tcp" or address != "0100007F" or int(fields[7]) != os.getuid():
                raise ValueError("Chrome Session listener not private")
            inodes.append(fields[9])
if len(inodes) != 1:
    raise ValueError("Chrome Session listener not unique")
owned = False
for fd in (proc / "fd").iterdir():
    try:
        owned |= fd.readlink() == Path("socket:[" + inodes[0] + "]")
    except FileNotFoundError:
        continue
if not owned:
    raise ValueError("Chrome Session listener not owned")
with connect("ws://127.0.0.1:" + port + path, open_timeout=3, close_timeout=1) as ws:
    ws.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
    response = json.loads(ws.recv(timeout=3))
    version = response["result"]["product"].removeprefix("Chrome/")
    if response["id"] != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Chrome Session version not confirmed")
    if sys.argv[1] == "close":
        ws.send(json.dumps({"id": 2, "method": "Browser.close"}))
    print(version)
"""
