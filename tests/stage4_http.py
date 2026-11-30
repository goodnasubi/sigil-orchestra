"""Exercise the pinned sigix and Argus processes through Orchestra's HTTP entry."""

import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryDirectory


HOST = "127.0.0.1"
KEY = bytes(range(32))
VIEWER = "u" + "11" * 16
OPERATOR = "u" + "22" * 16
BODY_LIMIT = 524288
COOKIE = "__Host-sigil_session=" + ("ab" * 32)


def bearer(subject, audience="sigil-orchestra", *, expired=False):
    def encoded(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    now = int(time.time())
    audience = audience.encode()
    subject = subject.encode()
    issued_at, expires_at = (now - 300, now - 1) if expired else (now, now + 300)
    payload = struct.pack(">QQH", issued_at, expires_at, len(audience)) + audience
    payload += struct.pack(">H", len(subject)) + subject
    wire = b"sigil1." + encoded(payload)
    return "Bearer " + (wire + b"." + encoded(hmac.digest(KEY, wire, hashlib.sha256))).decode()


class RuneSession(BaseHTTPRequestHandler):
    """Fixture for Rune Auth's GET /auth/session boundary."""

    def do_GET(self):
        if self.path != "/auth/session" or self.headers.get("Cookie") != COOKIE:
            self.send_error(401)
            return
        if self.server.pause_session.is_set():
            self.server.session_started.set()
            self.server.release_session.wait(timeout=3)
        body = json.dumps({"sub": OPERATOR}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ("/slow", "/delayed", "/capacity-hold"):
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/delayed":
            time.sleep(1.3)
        elif self.path == "/capacity-hold":
            self.server.capacity_started.set()
            self.server.release_capacity.wait(timeout=25)
        else:
            self.server.step_started.set()
            self.server.release_step.wait(timeout=5)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        try:
            self.wfile.write(b"{}")
        except BrokenPipeError:
            pass

    def log_message(self, *args):
        pass


def free_ports(count):
    with contextlib.ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in listeners:
            listener.bind((HOST, 0))
        return [listener.getsockname()[1] for listener in listeners]


def request(port, path, headers=None, method="GET", data=None):
    headers = dict(headers or {})
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    conn = http.client.HTTPConnection(HOST, port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


def request_raw(port, path, headers, body):
    conn = http.client.HTTPConnection(HOST, port, timeout=20)
    try:
        conn.request("POST", path, body=body, headers={**headers, "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


def padded_definition(workflow_id, size):
    """A valid definition padded with trailing whitespace to exactly ``size`` bytes."""
    text = json.dumps({
        "workflow_id": workflow_id,
        "steps": [{"step_id": "step", "target": {"type": "process", "name": "echo", "operation": "status"}}],
    }, separators=(",", ":")).encode()
    assert len(text) <= size
    return text + b" " * (size - len(text))


def exercise_body_limit(proxy, orchestra):
    """Orchestra's own 512 KiB body limit (BODY_LIMIT) must hold at both HTTP entries.

    sigix's request body limit is the std.http default (1 MiB), above Orchestra's, so a 512 KiB + 1 byte
    request passes sigix and is refused by Orchestra. Orchestra answers 413 and closes without reading the
    rest of the body; sigix, still writing the request upstream, reports that as 502.
    """
    operator = {"Authorization": bearer(OPERATOR)}
    for label, port, rejected in (("direct", orchestra, (413,)), ("sigix", proxy, (413, 502))):
        exact = request_raw(port, "/api/v1/workflows", operator, padded_definition(f"limit-{label}", BODY_LIMIT))
        assert exact[0] == 201, (label, exact)
        over = request_raw(port, "/api/v1/workflows", operator, padded_definition(f"over-{label}", BODY_LIMIT + 1))
        assert over[0] in rejected, (label, over)
        status, _ = request(port, f"/api/v1/workflows/over-{label}", operator)
        assert status == 404, (label, status)


def wait_for(probe, expected, timeout=20):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = probe()
            if expected(last):
                return last
        except OSError as error:
            last = repr(error)
        time.sleep(0.1)
    raise AssertionError(last)


@contextlib.contextmanager
def service(binary, arguments, work, **environment):
    log = work / (Path(binary).name + ".log")
    with log.open("w") as output:
        process = subprocess.Popen(
            [binary, *arguments],
            env={**os.environ, **{key: str(value) for key, value in environment.items()}},
            stdout=output, stderr=subprocess.STDOUT,
        )
        try:
            yield process
        except BaseException:
            print(f"{log.name}: {log.read_text()}", file=sys.stderr)
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def exercise(proxy, orchestra, argus, fixture):
    viewer = {"Authorization": bearer(VIEWER)}
    operator = {"Authorization": bearer(OPERATOR)}
    cookie = {"Cookie": COOKIE}
    dashboard = {**cookie, "X-Orchestra-Action": "1"}

    def expect(status, path, headers=None, method="GET", data=None):
        actual, body = request(proxy, path, headers, method, data)
        assert actual == status, (method, path, actual, body)
        return body

    expect(401, "/api/v1/portal")
    expect(401, "/dashboard")
    expect(401, "/api/v1/portal", cookie)
    expect(401, "/api/v1/portal", {"Authorization": bearer(OPERATOR, "wrong-audience")})
    expect(401, "/api/v1/portal", {"Authorization": bearer(OPERATOR, expired=True)})
    expect(401, "/api/v1/portal", {"Authorization": "Basic dGVzdDp0ZXN0"})
    conn = http.client.HTTPConnection(HOST, proxy, timeout=10)
    try:
        conn.putrequest("GET", "/api/v1/portal")
        conn.putheader("Authorization", operator["Authorization"])
        conn.putheader("Authorization", operator["Authorization"])
        conn.endheaders()
        response = conn.getresponse()
        assert response.status == 401, (response.status, response.read())
    finally:
        conn.close()
    expect(403, "/api/v1/portal", {"Authorization": bearer("u" + "33" * 16)})
    expect(403, "/api/v1/workflows", viewer, "POST", {})
    expect(403, "/api/v1/workflows/demo", viewer, "PUT", {})
    expect(403, "/api/v1/runs", viewer, "POST", {})
    expect(403, "/api/v1/runs/run-1/cancel", viewer, "POST", {})
    expect(403, "/api/v1/components/echo/start", viewer, "POST", {})
    expect(403, "/dashboard/api/v1/components/echo/start", cookie, "POST", {})
    assert "運用操作" not in expect(200, "/dashboard", viewer)
    assert "運用操作" in expect(200, "/dashboard", cookie)
    assert "運用操作" in expect(200, "/dashboard", operator)

    definition = {
        "workflow_id": "demo",
        "steps": [{"step_id": "step", "target": {"type": "process", "name": "echo", "operation": "status"}}],
    }
    assert json.loads(expect(201, "/api/v1/workflows", operator, "POST", definition)) == definition
    assert json.loads(expect(200, "/api/v1/workflows/demo", viewer)) == definition
    expect(400, "/api/v1/workflows/other", operator, "PUT", definition)
    expect(400, "/api/v1/workflows/invalid/id", operator, "PUT", definition)
    expect(400, "/api/v1/workflows/invalid/id", viewer)

    # Rune cannot complete until a separate authenticated state read returns.
    fixture.pause_session.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(request, orchestra, "/dashboard", cookie)
        try:
            assert fixture.session_started.wait(timeout=5), "Rune session lookup did not start"
            expect(200, "/api/v1/workflows/demo", viewer)
            assert not pending.done(), "Rune session lookup blocked other portal requests"
        finally:
            fixture.pause_session.clear()
            fixture.release_session.set()
        assert pending.result()[0] == 200
    definition["steps"][0]["timeout_seconds"] = 20
    expect(200, "/api/v1/workflows/demo", operator, "PUT", definition)
    assert json.loads(expect(200, "/api/v1/workflows/demo", viewer)) == definition

    for action in ("start", "restart", "stop"):
        expect(200, f"/dashboard/api/v1/components/echo/{action}", dashboard, "POST", {})
    run = {"workflow_id": "demo", "run_id": "run-1"}
    expect(201, "/dashboard/api/v1/runs", dashboard, "POST", run)
    expect(409, "/api/v1/runs", operator, "POST", run)
    wait_for(
        lambda: json.loads(expect(200, "/api/v1/runs/run-1", viewer))["state"],
        lambda state: state == "succeeded",
    )
    expect(409, "/api/v1/runs/run-1/cancel", operator, "POST", {})
    expect(404, "/api/v1/runs/missing/cancel", operator, "POST", {})

    delayed_definition = {
        "workflow_id": "delayed",
        "steps": [{
            "step_id": "sleep",
            "target": {"type": "http", "url": f"http://{HOST}:{fixture.server_port}/delayed"},
            "timeout_seconds": 3,
            "retry": {"max_retries": 0},
        }],
    }
    expect(201, "/api/v1/workflows", operator, "POST", delayed_definition)
    expect(201, "/api/v1/runs", operator, "POST", {"workflow_id": "delayed", "run_id": "wait-for-http"})
    wait_for(
        lambda: json.loads(expect(200, "/api/v1/runs/wait-for-http", viewer))["state"],
        lambda state: state == "succeeded",
        timeout=8,
    )

    slow_definition = {
        "workflow_id": "slow",
        "steps": [{
            "step_id": "sleep",
            "target": {"type": "http", "url": f"http://{HOST}:{fixture.server_port}/slow"},
        }],
    }
    expect(201, "/api/v1/workflows", operator, "POST", slow_definition)
    expect(201, "/api/v1/runs", operator, "POST", {"workflow_id": "slow", "run_id": "cancel-me"})
    try:
        assert fixture.step_started.wait(timeout=5), "HTTP step did not start"
        expect(409, "/api/v1/workflows/slow", operator, "PUT", slow_definition)
        expect(200, "/dashboard/api/v1/runs/cancel-me/cancel", dashboard, "POST", {})
    finally:
        fixture.release_step.set()
    assert json.loads(expect(200, "/api/v1/runs/cancel-me", viewer))["state"] == "cancelled"
    expect(200, "/api/v1/workflows/slow", operator, "PUT", slow_definition)

    def ingest_malicious():
        malicious = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "component": "test-source", "level": "INFO", "msg": "<script>test-source</script>",
        }
        conn = http.client.HTTPConnection(HOST, argus, timeout=10)
        try:
            conn.request("POST", "/ingest", body=(json.dumps(malicious) + "\n").encode())
            response = conn.getresponse()
            result = json.loads(response.read())
            assert response.status == 200 and result["accepted"] == 1, result
        finally:
            conn.close()

    ingest_malicious()
    state = wait_for(
        lambda: json.loads(expect(200, "/api/v1/portal", viewer)),
        lambda data: data["metrics"] and data["metrics"]["samples"] > 0
        and data["logs"] and any(entry["msg"] == "run_succeeded" for entry in data["logs"]["logs"]),
    )
    assert state["components"][0]["name"] == "echo"
    assert state["argus_components"]["components"]
    assert any(entry["msg"] == "run_succeeded" for entry in state["logs"]["logs"])
    # The dashboard lists only the newest 20 Argus logs, and Orchestra's own telemetry batches can arrive
    # after the ingest above and push the entry out of that window. Ingest again until it is shown, so
    # the escaping check does not depend on batch timing.
    for _ in range(5):
        html = expect(200, "/dashboard", cookie)
        if "&lt;script&gt;test-source&lt;/script&gt;" in html:
            break
        ingest_malicious()
    assert "部品の死活状態（Argus）" in html and "実行中の Run（Argus 集計）" in html
    assert "&lt;script&gt;test-source&lt;/script&gt;" in html
    assert "<script>test-source</script>" not in html
    conn = http.client.HTTPConnection(HOST, proxy, timeout=10)
    try:
        conn.request("GET", "/dashboard", headers=cookie)
        response = conn.getresponse()
        assert response.status == 200
        policy = response.getheader("Content-Security-Policy")
        script = re.search(rb"<script>(.*?)</script>", response.read(), re.S).group(1)
        digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
        script_src = next(value.strip() for value in policy.split(";") if value.strip().startswith("script-src "))
        assert script_src == f"script-src 'sha256-{digest}'"
    finally:
        conn.close()


def exercise_capacity(port, fixture):
    operator = {"Authorization": bearer(OPERATOR)}
    workflow = {
        "workflow_id": "capacity",
        "steps": [{
            "step_id": "hold",
            "target": {"type": "http", "url": f"http://{HOST}:{fixture.server_port}/capacity-hold"},
            "timeout_seconds": 30,
            "retry": {"max_retries": 0},
        }],
    }
    assert request(port, "/api/v1/workflows", operator, "POST", workflow)[0] == 201

    def start(run_id):
        return request(port, "/api/v1/runs", operator, "POST", {
            "workflow_id": "capacity", "run_id": run_id,
        })

    assert start("capacity-first")[0] == 201
    accepted = ["capacity-first"]
    try:
        assert fixture.capacity_started.wait(timeout=5)
        candidates = [f"capacity-{i}" for i in range(16)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(start, candidates))
        rejected = []
        for run_id, (status, body) in zip(candidates, responses):
            if status == 201:
                accepted.append(run_id)
            else:
                assert status == 503 and json.loads(body) == {"error": "run_capacity_exceeded"}, (status, body)
                assert request(port, f"/api/v1/runs/{run_id}", operator)[0] == 404
                rejected.append(run_id)
        assert len(accepted) == 16 and len(rejected) == 1
        assert start(accepted[0])[0] == 409
    finally:
        fixture.release_capacity.set()

    def state(run_id):
        status, body = request(port, f"/api/v1/runs/{run_id}", operator)
        assert status == 200, (run_id, status, body)
        return json.loads(body)["state"]

    wait_for(lambda: all(state(run_id) == "succeeded" for run_id in accepted), bool)
    assert start(rejected[0])[0] == 201
    wait_for(lambda: state(rejected[0]), lambda value: value == "succeeded")


def main(orchestra_binary, sigix_binary, argus_binary):
    with TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
        work = Path(directory)
        orchestra, proxy, argus = free_ports(3)
        rune = stack.enter_context(ThreadingHTTPServer((HOST, 0), RuneSession))
        rune.pause_session = threading.Event()
        rune.session_started = threading.Event()
        rune.release_session = threading.Event()
        rune.step_started = threading.Event()
        rune.release_step = threading.Event()
        rune.capacity_started = threading.Event()
        rune.release_capacity = threading.Event()
        thread = threading.Thread(target=rune.serve_forever, daemon=True)
        thread.start()
        stack.callback(rune.shutdown)
        stack.enter_context(service(
            argus_binary, [], work, ORCHESTRA_ARGUS_PORT=argus, ORCHESTRA_ARGUS_DB=work / "argus",
        ))
        wait_for(lambda: request(argus, "/healthz"), lambda response: response[0] == 200)
        args = f"[{work / 'orchestra'},--role,{VIEWER},viewer,--role,{OPERATOR},operator,"
        args += f"--component,echo,sha256:{'a' * 64}]"
        stack.enter_context(service(
            orchestra_binary, [args], work, ORCHESTRA_PORT=orchestra, ORCHESTRA_ARGUS_PORT=argus,
            ORCHESTRA_RUNE_PORT=rune.server_port, ORCHESTRA_BEARER_KEY_HEX=KEY.hex(),
            ORCHESTRA_HTTP_STEP_PORT=rune.server_port,
        ))
        wait_for(lambda: request(orchestra, "/"), lambda response: response[0] == 401)
        config = work / "sigix.json"
        config.write_text(json.dumps({
            "listen": f"{HOST}:{proxy}",
            "routes": [{"prefix": "/", "type": "proxy", "backends": [f"{HOST}:{orchestra}"]}],
        }))
        stack.enter_context(service(sigix_binary, [f"[--config={config}]"], work))
        wait_for(lambda: request(proxy, "/"), lambda response: response[0] == 401)
        exercise(proxy, orchestra, argus, rune)
        exercise_body_limit(proxy, orchestra)
        exercise_capacity(orchestra, rune)


if __name__ == "__main__":
    main(*sys.argv[1:])
