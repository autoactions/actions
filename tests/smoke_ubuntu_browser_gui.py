"""Actual host → manual container → host Profile handoff, with synthetic data."""
import base64
import http.server
import signal
import sys
import threading
from unittest.mock import patch
import json
import socket
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import time
import urllib.request

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/ubuntu_browser_gui.py"
sys.path.insert(0, str(SCRIPT.parent))
from ubuntu_browser_gui import ManualBrowser, mark_closed, clean_evidence


def smoke_admission(gui, port):
    def connect(expected):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            request = ("GET /websocket HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                       "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
            sock.sendall(request.encode())
            assert sock.recv(4096).startswith(f"HTTP/1.1 {expected}".encode())
            if expected == 101:
                return sock
        except BaseException:
            sock.close()
            raise
        sock.close()

    def wait_state(expected):
        end = time.monotonic() + 8
        while gui("connection_state") != expected:
            assert time.monotonic() < end, expected
            time.sleep(.2)

    assert gui("connection_state") == "clear"
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=4):
        pass
    assert gui("connection_state") == "clear"
    assert gui("freeze") == "clear"
    connect(403)
    assert gui("release") == "clear"
    with connect(101):
        wait_state("busy")
        assert gui("freeze") == "busy"
        connect(403)
        assert gui("connection_state") == "busy"
        assert gui("release") == "clear"
        assert gui("connection_state") == "busy"
    wait_state("clear")
    assert gui("freeze") == "clear"
    connect(403)
    assert gui("release") == "clear"
    with connect(101):
        pass
    print("Actual GUI connection, freeze, existing connection preservation and release verified")


PAGE = r"""<!doctype html><meta charset="utf-8">
<style>html,body{margin:0;width:100%;height:100%;background:#166534;color:white}
main{width:50%;height:80%;background:#9f1239;font-size:36px}</style>
<main>RCA manual handoff fixture / 中文</main>
<script>
(async () => {
 const request = indexedDB.open('rca-fixture', 1);
 const db = await new Promise((resolve, reject) => {
   request.onupgradeneeded = () => request.result.createObjectStore('markers');
   request.onsuccess = () => resolve(request.result);
   request.onerror = reject;
 });
 const old = await new Promise((resolve, reject) => {
   const req = db.transaction('markers').objectStore('markers').get('id');
   req.onsuccess = () => resolve(req.result || 'none'); req.onerror = reject;
 });
 const values = [document.cookie.match(/(?:^|; )rca1119=([^;]*)/)?.[1] || 'none',
                 localStorage.getItem('id') || 'none', old];
 const value = new URL(location).searchParams.get('write');
 if (value) {
   document.cookie = 'rca1119='+value+'; Path=/; Max-Age=86400; SameSite=Lax';
   localStorage.setItem('id',value);
   await new Promise((resolve,reject) => {
     const tx=db.transaction('markers','readwrite');
     tx.objectStore('markers').put(value,'id'); tx.oncomplete=resolve; tx.onerror=reject;
   });
 }
 db.close();
 document.title = 'rca1119:'+values.join(',')+':'+(value||'read');
})().catch(() => { document.title='rca1119:error'; });
</script>"""


class Fixture(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def host_chrome(profile, home, url, title):
    process = subprocess.Popen(["google-chrome", "--headless", "--no-first-run",
        "--no-default-browser-check", "--password-store=basic", "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1", f"--user-data-dir={profile}", url],
        env={"PATH":"/usr/bin:/bin","HOME":str(home),"LANG":"C.UTF-8"},
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and process.poll() is None:
            try:
                port, path = (profile / "DevToolsActivePort").read_text().splitlines()
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as response:
                    if any(page.get("title")==title for page in json.load(response)):
                        break
            except (OSError,ValueError):
                pass
            time.sleep(.2)
        else:
            raise AssertionError(f"host Chrome did not read {title}")
        subprocess.run(["node","-e",
            "const ws=new WebSocket(process.argv[1]);"
            "const t=setTimeout(()=>process.exit(1),5000);"
            "ws.onopen=()=>ws.send(JSON.stringify({id:1,method:'Browser.close'}));"
            "ws.onclose=()=>{clearTimeout(t);process.exit(0)};",
            f"ws://127.0.0.1:{port}{path}"],check=True,timeout=7)
        assert process.wait(timeout=10)==0
        assert not os.path.lexists(profile/"SingletonLock")
        prefs=json.loads((profile/"Default/Preferences").read_text())
        assert prefs["profile"]["exit_type"]=="Normal"
        mark_closed(profile)
    finally:
        if process.poll() is None:
            os.killpg(process.pid,signal.SIGTERM)
            process.wait(timeout=10)


def main():
    with tempfile.TemporaryDirectory(prefix="gui-smoke-", dir=os.environ["RUNNER_TEMP"]) as root:
        stage = Path(root)/"session-rca"/"browser-gui-tools"
        stage.mkdir(parents=True,mode=0o700)
        stage.parent.chmod(0o700)
        for source in (SCRIPT,SCRIPT.with_name("start-chrome.sh")):
            target=stage/source.name
            shutil.copyfile(source,target)
            target.chmod(0o600)
        helper=stage/SCRIPT.name
        env={"PATH":"/usr/bin:/bin","RUNNER_TEMP":root}
        with patch.dict(os.environ,{"RUNNER_TEMP":root}):
            browser=ManualBrowser()
        def gui(action):
            result=subprocess.run(["/usr/bin/python3",str(helper),action],env=env,
                                  text=True,capture_output=True,timeout=300)
            assert result.returncode==0,result.stderr
            return json.loads(result.stdout)
        assert gui("status")=={"state":"absent"}
        # Same name alone must not confer ownership.
        image=subprocess.check_output(["bash",str(SCRIPT.with_name("start-chrome.sh")),"image"],text=True).strip()
        foreign=subprocess.check_output(["docker","run","-d","--rm","--network","none","--name",browser.name,
            "--entrypoint","/bin/sleep",image,"60"],text=True).strip()
        try:
            for action in ("start","stop","status"):
                result=subprocess.run(["/usr/bin/python3",str(helper),action],env=env,text=True,capture_output=True)
                assert result.returncode!=0 and "ownership not confirmed" in result.stderr,result.stderr
            assert subprocess.check_output(["docker","inspect","-f","{{.State.Running}}",foreign],text=True).strip()=="true"
        finally:
            subprocess.run(["docker","rm","-f",foreign],check=True,stdout=subprocess.DEVNULL)
        browser.profile.parent.mkdir(mode=0o700)
        browser.profile.mkdir(mode=0o700)
        home=Path(root)/"synthetic-home"; home.mkdir(mode=0o700)
        # One isolated origin reachable from host and container; no forwarding of
        # the real Session's localhost or account data.
        gateway=subprocess.check_output(["docker","network","inspect","bridge","--format",
            "{{(index .IPAM.Config 0).Gateway}}"],text=True).strip()
        with http.server.ThreadingHTTPServer((gateway,0),Fixture) as server:
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            url=f"http://{gateway}:{server.server_port}/"
            try:
                host_chrome(browser.profile,home,url+"?write=host","rca1119:none,none,none:host")
                assert clean_evidence(browser.profile)
                info=gui("start")
                assert info["state"]=="ready" and info==gui("status")
                assert not clean_evidence(browser.profile)
                container=info["container"]
                # Real display input, not an external CDP port.
                def inside(*args):
                    return subprocess.check_output(["docker","exec","-u",f"{os.getuid()}:{os.getgid()}",
                        container,*args],text=True,timeout=10).strip()
                inside("xdotool","key","ctrl+l")
                inside("xdotool","type",url+"?write=manual")
                inside("xdotool","key","Return")
                deadline=time.monotonic()+20
                while time.monotonic()<deadline:
                    title=inside("xdotool","getactivewindow","getwindowname")
                    if "rca1119:host,host,host:manual" in title:
                        break
                    time.sleep(.2)
                else:
                    raise AssertionError(f"manual browser did not read host state: {title}")
                # Check actual root display pixels, not only a window title.
                colors=inside("python3","-c",
                    "from PIL import ImageGrab; im=ImageGrab.grab().convert('RGB'); "
                    "print(len(im.resize((32,32)).getcolors(1024)))")
                assert int(colors)>10,"manual browser display appears blank"
                smoke_admission(gui,info["port"])
                assert gui("close")=={"state":"absent"}
                assert clean_evidence(browser.profile)
                assert not os.path.lexists(browser.profile/"SingletonLock")
                browser.profile.with_suffix(".clean-close").unlink()
                host_chrome(browser.profile,home,url+"?read=1","rca1119:manual,manual,manual:read")
                assert clean_evidence(browser.profile)
                print("Actual same-version host/container/host Cookie, LocalStorage, IndexedDB, GUI pixels and normal exits verified")
                # Exercise the actual encrypted archive with real browser
                # state, not only the small unit-test archive fixture.
                import secrets
                import session_browser_cache as cache
                snapshot = Path(root)/"synthetic-cache"
                snapshot.mkdir(mode=0o700)
                recovered_root = Path(root)/"synthetic-next-run"
                recovered_root.mkdir(mode=0o700)
                recovered_profile = recovered_root/"browser-profile"
                recovered_home = recovered_root/"browser-home"
                recovered_home.mkdir(mode=0o700)
                encrypted = snapshot/"profile.enc"
                scope = cache.namespace("synthetic/fixture", "chrome")
                key_material = secrets.token_hex(32)
                with patch.dict(os.environ, {cache.KEY_ENV: key_material}):
                    cache.save_closed_profile(browser.profile, encrypted, scope, "1119-1",
                                              key_material=key_material)
                    assert cache.restore_profile(encrypted, recovered_profile, scope,
                        cache.validate_browser_version, key_material=key_material) == "restored"
                host_chrome(recovered_profile,recovered_home,url+"?read=1",
                    "rca1119:manual,manual,manual:read")
                assert clean_evidence(recovered_profile)
                print("Actual encrypted Chrome Profile restore in a separate directory: all three markers verified")
            finally:
                server.shutdown();thread.join(timeout=3)
                assert gui("stop")=={"state":"absent"}


if __name__=="__main__":
    main()
