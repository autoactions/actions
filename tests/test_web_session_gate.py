import http.client
import http.server
import importlib.util
import json
import os
import signal
import sys
from types import SimpleNamespace
from pathlib import Path
import contextlib
import io
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/web_session_gate.py"
sys.path.insert(0,str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("web_session_gate", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
ORIGIN = "https://code-server.sessions.example.invalid"
HOST = ORIGIN[8:]
ATTEMPT = "123e4567-e89b-42d3-a456-426614174000"

def fixture():
    calls=[]
    deadline=int(time.time())+300
    def exchange(payload):
        calls.append(payload)
        return dict(allowed=True,attempt_id=ATTEMPT,session_url=ORIGIN,
                    github_run_id=42,github_run_attempt=1,expires_at=deadline*1000)
    return gate.Gate(ATTEMPT,42,1,deadline,lambda:ORIGIN,exchange),calls

class GateTests(unittest.TestCase):
    def test_bound_browser_exchange_and_replay(self):
        g,calls=fixture()
        location,cookie=g.login(ORIGIN)
        start=urllib.parse.parse_qs(urllib.parse.urlsplit(location).fragment)
        auth,_=gate.read_cookies(cookie.split(";")[0])
        body=dict(code=gate.random_value(),state=start["state"][0])
        self.assertIsNone(g.redeem(ORIGIN,{gate.STATE_COOKIE:gate.random_value()},body))
        self.assertEqual(g.last_redeem_result,"preauth_cookie_mismatch")
        self.assertEqual(calls,[])
        access=g.redeem(ORIGIN,auth,body)
        self.assertIsNotNone(access)
        self.assertEqual(g.last_redeem_result,"success")
        self.assertEqual(gate.digest(calls[0]["verifier"]),start["challenge"][0])
        self.assertNotIn("verifier",start)
        self.assertIsNone(g.redeem(ORIGIN,auth,body))
        self.assertEqual(g.last_redeem_result,"unknown_or_expired_state")
        self.assertEqual(len(calls),1)
        cookies,forwarded=gate.read_cookies(access.split(";")[0]+"; application=keep")
        self.assertTrue(g.allowed(cookies))
        self.assertEqual(forwarded,"application=keep")
        self.assertFalse(fixture()[0].allowed(cookies))
        with mock.patch.object(gate.time,"time",return_value=g.deadline+1):
            self.assertFalse(g.allowed(cookies))
    def test_login_refresh_reuses_challenge_without_renewing_and_capacity_recovers(self):
        g,_=fixture()
        now=int(time.time())
        with mock.patch.object(gate.time,"time",return_value=now):
            location,cookie=g.login(ORIGIN)
            auth,_=gate.read_cookies(cookie.split(";")[0])
            browser=auth[gate.STATE_COOKIE]
            for _ in range(gate.MAX_PENDING-1):
                self.assertIsNotNone(g.login(ORIGIN))
            self.assertEqual(len(g.pending),gate.MAX_PENDING)
            self.assertIsNone(g.login(ORIGIN))
        with mock.patch.object(gate.time,"time",return_value=now+5):
            repeated,refreshed_cookie=g.login(ORIGIN,browser)
            self.assertEqual(repeated,location)
            self.assertEqual(refreshed_cookie.split(";")[0],cookie.split(";")[0])
            self.assertEqual(len(g.pending),gate.MAX_PENDING)
            self.assertEqual(g.login_retry_after(),295)
            self.assertIn("Max-Age=295",refreshed_cookie)
        # Test recovery before the original physical deadline, not a renewal.
        g.deadline=now+301
        with mock.patch.object(gate.time,"time",return_value=now+300):
            new_location,_=g.login(ORIGIN,browser)
            self.assertNotEqual(new_location,location)
            self.assertEqual(len(g.pending),1)

    def test_final_ready_checks_upstream_tunnel_and_public_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/"web-session-gate"
            root.mkdir()
            (root/"origin").write_text(ORIGIN)
            (root/"service").write_text("code-server")
            (root/"ready").touch()
            (root/"instance").write_text("a"*32)
            (root.parent/"session-tunnel-url").write_text(ORIGIN)
            tunnel=mock.Mock(return_value=123)
            def local(port,host):
                return (302,"/_session/login") if port==gate.GATE_PORT else (200,None)
            with mock.patch.dict(sys.modules,{"session_tunnel":SimpleNamespace(tunnel_pid=tunnel,valid_origin=__import__("session_tunnel").valid_origin)}), \
                 mock.patch.object(gate,"probe_local",side_effect=local) as health, \
                 mock.patch.object(gate,"probe_public",return_value=True) as public:
                gate.check(root)
                public.assert_called_once_with(ORIGIN,"a"*32)
                tunnel.return_value=None
                with self.assertRaisesRegex(ValueError,"tunnel"):gate.check(root)
                tunnel.return_value=123
                health.side_effect=lambda port,host: (302,"/_session/login") if port==gate.GATE_PORT else (503,None)
                with self.assertRaisesRegex(ValueError,"upstream"):gate.check(root)
                health.side_effect=local
                public.return_value=False
                with self.assertRaisesRegex(ValueError,"public"):gate.check(root)
                public.return_value=True
                tunnel.side_effect=[123,None]
                with self.assertRaisesRegex(ValueError,"changed"):gate.check(root)
                tunnel.side_effect=None
                (root.parent/"session-tunnel-url").write_text("https://other.trycloudflare.com")
                with self.assertRaisesRegex(ValueError,"tunnel"):gate.check(root)

    def test_public_redirect_requires_current_instance_marker(self):
        response=mock.Mock(status=302)
        connection=mock.Mock()
        connection.getresponse.return_value=response
        with mock.patch.object(gate.http.client,"HTTPSConnection",return_value=connection):
            for marker,expected in [("a"*32,True),("b"*32,False),(None,False)]:
                response.getheader.side_effect=lambda key: {
                    "Location":"/_session/login","X-Session-Instance":marker}.get(key)
                self.assertEqual(gate.probe_public(ORIGIN,"a"*32),expected)

    @unittest.skipUnless(sys.platform == "linux", "Linux /proc and pidfd ownership test")
    def test_cleanup_does_not_signal_unowned_process(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"],start_new_session=True)
            try:
                (root/"pid").write_text(str(p.pid))
                (root/"origin").write_text(ORIGIN)
                with self.assertRaisesRegex(ValueError,"ownership"):
                    gate.stop(root)
                self.assertIsNone(p.poll())
                self.assertTrue((root/"pid").exists())
                self.assertFalse((root/"origin").exists())
            finally:
                p.terminate();p.wait(timeout=3)

    def test_broker_http_failure_is_classified_without_request_values(self):
        import urllib.error
        g,_=fixture()
        location,cookie=g.login(ORIGIN)
        q=urllib.parse.parse_qs(urllib.parse.urlsplit(location).fragment)
        auth,_=gate.read_cookies(cookie.split(";")[0])
        g.exchange=mock.Mock(side_effect=urllib.error.HTTPError(gate.BROKER,403,"Denied",None,None))
        with self.assertRaises(urllib.error.HTTPError):
            g.redeem(ORIGIN,auth,dict(code=gate.random_value(),state=q["state"][0]))
        self.assertEqual(g.last_redeem_result,"broker_http_403")
        self.assertIn('Authorization denied (HTTP "+r.status+")',gate.CALLBACK)
        self.assertNotIn("verifier",g.last_redeem_result)
        g.exchange.side_effect.close()

    def test_real_local_gate_preserves_denied_vs_unavailable_upstream(self):
        import urllib.error
        g,_=fixture()
        server=http.server.ThreadingHTTPServer(("127.0.0.1",0),gate.Handler)
        server.gate=g
        server.daemon_threads=True
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            for upstream_status,expected in ((403,403),(429,403),(503,503)):
                location,cookie=g.login(ORIGIN)
                state=urllib.parse.parse_qs(urllib.parse.urlsplit(location).fragment)["state"][0]
                g.exchange=mock.Mock(side_effect=urllib.error.HTTPError(
                    gate.BROKER,upstream_status,"Private downstream details",None,None))
                connection=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
                try:
                    payload=json.dumps({"code":gate.random_value(),"state":state})
                    connection.request("POST","/_session/redeem",payload,headers={
                        "Host":HOST,"Origin":ORIGIN,"Cookie":cookie.split(";")[0],
                        "Content-Type":"application/json"})
                    response=connection.getresponse()
                    self.assertEqual(response.status,expected)
                    self.assertNotIn(b"Private downstream",response.read())
                    self.assertEqual(g.last_redeem_result,f"broker_http_{upstream_status}")
                finally:
                    connection.close()
                g.exchange.side_effect.close()
        finally:
            server.shutdown();server.server_close()

    def test_cleanup_receipt_emits_only_safe_bounded_outcome(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            (root/"service.log").write_bytes(
                b"SECRET_TOKEN=never-print-me\n"
                b"Web Session redeem outcome: broker_http_403\n"
                b"Cookie: private-cookie\n")
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                gate.report_redeem_result(root)
            self.assertEqual(output.getvalue(),"Web Session redeem outcome: broker_http_403\n")
            (root/"service.log").write_text("Web Session redeem outcome: user_data_123\n")
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                gate.report_redeem_result(root)
            self.assertEqual(output.getvalue(),"")

    def test_wrong_origin_and_duplicate_cookie(self):
        g,_=fixture()
        self.assertEqual(g.target(HOST),ORIGIN)
        self.assertIsNone(g.target(HOST+".evil.test"))
        name=gate.ACCESS_COOKIE+"="+gate.random_value()
        with self.assertRaises(ValueError):gate.read_cookies(name+"; "+name)
    def test_unknown_exchange_not_replayed(self):
        g,_=fixture()
        location,cookie=g.login(ORIGIN)
        q=urllib.parse.parse_qs(urllib.parse.urlsplit(location).fragment)
        auth,_=gate.read_cookies(cookie.split(";")[0])
        data=dict(code=gate.random_value(),state=q["state"][0])
        g.exchange=mock.Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):g.redeem(ORIGIN,auth,data)
        self.assertEqual(g.last_redeem_result,"broker_unavailable")
        self.assertIsNone(g.redeem(ORIGIN,auth,data))
        self.assertEqual(g.exchange.call_count,1)

class Echo(http.server.BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*args):pass
    def do_GET(self):
        if self.path=="/ws":
            import hashlib,base64
            key=self.headers["Sec-WebSocket-Key"]
            accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101)
            self.send_header("Upgrade","websocket");self.send_header("Connection","Upgrade")
            self.send_header("Sec-WebSocket-Accept",accept);self.end_headers()
            self.connection.settimeout(10)
            if self.rfile.read(2)==b"\x81\x85":
                mask=self.rfile.read(4);payload=self.rfile.read(5)
                if bytes(x^mask[i%4] for i,x in enumerate(payload))==b"probe":
                    self.wfile.write(b"\x81\x06mvp-ok");self.wfile.flush()
            self.close_connection=True
            return
        self.body()
    def do_POST(self):self.body()
    def body(self):
        b=json.dumps(dict(cookie=self.headers.get("Cookie"),authorization=self.headers.get("Authorization"),proto=self.headers.get("X-Forwarded-Proto"))).encode()
        self.send_response(200);self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)


@unittest.skipUnless(Path("/usr/sbin/nginx").is_file(),"Nginx required for real local proxy tests")
class ProxyTests(unittest.TestCase):
    def test_actual_nginx(self):
        g,_=fixture()
        auth=http.server.ThreadingHTTPServer(("127.0.0.1",0),gate.Handler);auth.gate=g;auth.daemon_threads=True
        backend=http.server.ThreadingHTTPServer(("127.0.0.1",0),Echo);backend.daemon_threads=True
        for server in (auth,backend):threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                with socket.socket() as s:s.bind(("127.0.0.1",0));port=s.getsockname()[1]
                (Path(td)/"nginx.conf").write_text(gate.proxy_config(port,auth.server_port,backend.server_port,"a"*32))
                command=["/usr/sbin/nginx","-p",td+"/","-c","nginx.conf"]
                subprocess.run(command+["-t"],check=True,capture_output=True,timeout=5)
                p=subprocess.Popen(command+["-g","daemon off;"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                def request(method,path="/",headers=None,body=None):
                    c=http.client.HTTPConnection("127.0.0.1",port,timeout=3)
                    try:
                        c.request(method,path,body,{"Host":HOST,**(headers or {})})
                        r=c.getresponse();return r.status,r.getheaders(),r.read()
                    finally:c.close()
                try:
                    for _ in range(30):
                        try:request("GET");break
                        except OSError:time.sleep(.1)
                    else:self.fail("proxy not ready")
                    st,headers,_=request("GET")
                    self.assertEqual(st,302)
                    self.assertEqual(dict(headers)["X-Session-Instance"],"a"*32)
                    self.assertEqual(request("GET","/_session/auth")[0],404)
                    self.assertEqual(request("POST",headers={"Origin":ORIGIN})[0],401)
                    self.assertEqual(request("GET",headers={"Upgrade":"websocket","Origin":ORIGIN})[0],401)
                    self.assertEqual(request("POST",headers={"Origin":"https://evil.test"})[0],403)
                    st,h,_=request("GET","/_session/login");self.assertEqual(st,302)
                    hdr=dict(h);q=urllib.parse.parse_qs(urllib.parse.urlsplit(hdr["Location"]).fragment)
                    cookie=hdr["Set-Cookie"].split(";")[0]
                    for _ in range(gate.MAX_PENDING-1):
                        self.assertEqual(request("GET","/_session/login")[0],302)
                    st,h,_=request("GET","/_session/login")
                    self.assertEqual(st,429);self.assertGreater(int(dict(h)["Retry-After"]),0)
                    st,h,_=request("GET","/_session/login",{"Cookie":cookie})
                    self.assertEqual(st,302);self.assertEqual(dict(h)["Location"],hdr["Location"])
                    b=json.dumps(dict(code=gate.random_value(),state=q["state"][0]))
                    st,h,_=request("POST","/_session/redeem",{"Origin":ORIGIN,"Cookie":cookie,"Content-Type":"application/json"},b)
                    self.assertEqual(st,204)
                    access=next(v for k,v in h if k.lower()=="set-cookie" and v.startswith(gate.ACCESS_COOKIE+"=")).split(";")[0]
                    st,_,body=request("GET",headers={"Cookie":access+"; application=keep","Authorization":"spoof","X-Forwarded-Proto":"http"})
                    self.assertEqual(st,200);self.assertEqual(json.loads(body),dict(cookie="application=keep",authorization=None,proto="https"))
                    self.assertEqual(request("POST",headers={"Cookie":access,"Origin":"https://evil.test"})[0],403)
                    self.assertEqual(request("POST",headers={"Cookie":access,"Origin":ORIGIN})[0],200)
                    with socket.create_connection(("127.0.0.1",port),timeout=3) as s:
                        s.sendall((f"GET /ws HTTP/1.1\r\nHost: {HOST}\r\nOrigin: {ORIGIN}\r\nCookie: {access}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").encode())
                        f=s.makefile("rb");self.assertIn(b" 101 ",f.readline())
                        while f.readline() not in (b"\r\n",b""):pass
                        mask=b"1234";s.sendall(b"\x81\x85"+mask+bytes(x^mask[i%4] for i,x in enumerate(b"probe")))
                        self.assertEqual(f.read(8),b"\x81\x06mvp-ok")
                finally:
                    p.terminate();p.wait(timeout=5)
        finally:
            for server in (auth,backend):server.shutdown();server.server_close()

    def test_supervisor_sigkill_still_closes_existing_websocket(self):
        # Real supervisor + Nginx + loopback WS backend. The only stub is
        # the online Owner exchange, which is not part of this fault.
        backend=http.server.ThreadingHTTPServer(("127.0.0.1",0),Echo)
        backend.daemon_threads=True
        threading.Thread(target=backend.serve_forever,daemon=True).start()
        with tempfile.TemporaryDirectory() as td, socket.socket() as port1, socket.socket() as port2:
            root=Path(td)/"gate"
            root.mkdir()
            (root/"service").write_text("code-server")
            port1.bind(("127.0.0.1",0));port2.bind(("127.0.0.1",0))
            gate_port,auth_port=port1.getsockname()[1],port2.getsockname()[1]
            port1.close();port2.close()
            script="""
import sys,functools
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import web_session_gate as g
root=Path(sys.argv[2])
g.GATE_PORT,g.AUTH_PORT,backend=map(int,sys.argv[3:6])
g.backend_port=lambda root: backend
g.proxy_config=functools.partial(g.proxy_config,g.GATE_PORT,g.AUTH_PORT)
attempt,origin=sys.argv[6:8]
deadline=int(g.time.time())+300
def exchange(p):
    return dict(allowed=True,attempt_id=attempt,session_url=origin,github_run_id=42,github_run_attempt=1,expires_at=deadline*1000)
g.Gate.__init__.__defaults__=(exchange,)
g.serve(root,attempt,42,1,deadline)
"""
            p=subprocess.Popen([sys.executable,"-c",script,str(SCRIPT.parent),str(root),
                                str(gate_port),str(auth_port),str(backend.server_port),ATTEMPT,ORIGIN],
                               start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            (root/"pid").write_text(str(p.pid))
            try:
                for _ in range(60):
                    if p.poll() is not None:self.fail("supervisor exited")
                    if (root/"ready").is_file():break
                    time.sleep(.05)
                else:self.fail("supervisor not ready")
                gate.publish_origin(root,ORIGIN)
                def request(method,path,headers=None,body=None):
                    c=http.client.HTTPConnection("127.0.0.1",gate_port,timeout=3)
                    try:
                        c.request(method,path,body,{"Host":HOST,**(headers or {})})
                        r=c.getresponse();return r.status,r.getheaders(),r.read()
                    finally:c.close()
                st,h,_=request("GET","/_session/login");self.assertEqual(st,302)
                hdr=dict(h);q=urllib.parse.parse_qs(urllib.parse.urlsplit(hdr["Location"]).fragment)
                st,h,_=request("POST","/_session/redeem",{"Origin":ORIGIN,"Cookie":hdr["Set-Cookie"].split(";")[0],"Content-Type":"application/json"},json.dumps(dict(code=gate.random_value(),state=q["state"][0])))
                self.assertEqual(st,204)
                access=next(v for k,v in h if k.lower()=="set-cookie" and v.startswith(gate.ACCESS_COOKIE+"=")).split(";")[0]
                with socket.create_connection(("127.0.0.1",gate_port),timeout=3) as s:
                    s.sendall((f"GET /ws HTTP/1.1\r\nHost: {HOST}\r\nOrigin: {ORIGIN}\r\nCookie: {access}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").encode())
                    with s.makefile("rb") as f:
                        self.assertIn(b" 101 ",f.readline())
                        while f.readline() not in (b"\r\n",b""):pass
                        p.kill();p.wait(timeout=3)
                        # Existing upgraded transport survives loss of the
                        # auth process until the orphan Nginx is terminated.
                        gate.stop(root)
                        self.assertEqual(f.read(1),b"")
                for port in (gate_port,auth_port):
                    with self.assertRaises(OSError):
                        socket.create_connection(("127.0.0.1",port),timeout=.5)
                self.assertFalse((root/"pid").exists())
                gate.stop(root)
            finally:
                # Only the isolated test process group created above.
                try:os.killpg(p.pid,signal.SIGKILL)
                except ProcessLookupError:pass
                p.wait(timeout=3)
                backend.shutdown();backend.server_close()

class ServicePortTests(unittest.TestCase):
    def test_only_reviewed_service_backends_are_forwarded(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            for service,port in (("code-server",8080),("chrome",3000)):
                (root/"service").write_text(service)
                self.assertEqual(gate.backend_port(root),port)
                self.assertIn(f"proxy_pass http://127.0.0.1:{port};",
                              gate.proxy_config(backend_port=gate.backend_port(root)))
            for invalid in ("openlist","../3000",""):
                (root/"service").write_text(invalid)
                with self.assertRaisesRegex(ValueError,"unknown gate service"):
                    gate.backend_port(root)


class ManagedGateTests(unittest.TestCase):
    def test_expired_parent_cannot_create_a_gate(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "SESSION_SERVICE":"ubuntu-browser","ATTEMPT_ID":ATTEMPT,"GITHUB_RUN_ID":"42",
            "GITHUB_RUN_ATTEMPT":"1","SESSION_BROWSER_PARENT_DEADLINE":str(int(time.time())-1),
            "SESSION_BROWSER_GUI_PORT":"12345"}):
            root=Path(td)/"web-session-gate"
            with self.assertRaisesRegex(ValueError,"deadline"):
                gate.managed_serve(root)
            self.assertFalse(root.exists())

    @unittest.skipUnless(Path("/usr/sbin/nginx").is_file(), "Nginx required")
    def test_managed_gate_uses_fixed_outer_port_and_exits_with_parent_deadline(self):
        backend=http.server.ThreadingHTTPServer(("127.0.0.1",0),Echo)
        backend.daemon_threads=True
        threading.Thread(target=backend.serve_forever,daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root=Path(td)/"web-session-gate"
                env=dict(os.environ,RUNNER_TEMP=td,SESSION_SERVICE="ubuntu-browser",
                         ATTEMPT_ID=ATTEMPT,GITHUB_RUN_ID="42",GITHUB_RUN_ATTEMPT="1",
                         SESSION_BROWSER_PARENT_DEADLINE=str(int(time.time())+4),
                         SESSION_BROWSER_GUI_PORT=str(backend.server_port))
                proc=subprocess.Popen([sys.executable,str(SCRIPT),"managed-serve"],env=env,
                                      start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                try:
                    for _ in range(50):
                        if proc.poll() is not None:self.fail("managed gate exited early")
                        if (root/"ready").is_file():break
                        time.sleep(.05)
                    else:self.fail("managed gate not ready")
                    port=gate.gate_port(root)
                    self.assertEqual(port,gate.GATE_PORT)
                    self.assertNotEqual(port,backend.server_port)
                    origin="https://ubuntu.sessions.example.invalid"
                    gate.publish_origin(root,origin)
                    self.assertEqual(gate.check_local(root),origin)
                    self.assertEqual(os.getpgid(int((root/"nginx.pid").read_text())),proc.pid)
                    self.assertEqual(proc.wait(timeout=8),0)
                    self.assertFalse((root/"ready").exists())
                    with self.assertRaises(OSError):socket.create_connection(("127.0.0.1",port),timeout=.5)
                finally:
                    try:os.killpg(proc.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    proc.wait(timeout=3)
        finally:
            backend.shutdown();backend.server_close()
