"""Opt-in, isolated 60 s load test against the real loopback task status route."""
import http.client
import json
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn
from app.main import create_app


def run(root, seconds=60):
    app = create_app(data_dir=root, force_fallback_vault=True, enable_ntfy_listener=False)
    db = app.state.db
    db.ensure_builtin_tool_pool()
    ids = [app.state.orchestrator.create_task(prompt="load probe")["task_id"] for _ in range(5)]
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", access_log=False))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    address = sock.getsockname()
    thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
    thread.start()
    start = []
    gate = threading.Barrier(15, action=lambda:start.append(time.perf_counter()))

    def worker(i):
        with_http = i >= 5
        conn = http.client.HTTPConnection(*address, timeout=5)
        latencies, errors = [], []
        gate.wait(timeout=10)
        try:
            tick = 0
            while time.perf_counter() < start[0]+seconds:
                if not with_http:
                    if tick >= 40*seconds:
                        break
                    time.sleep(max(0, start[0]+tick/40-time.perf_counter()))
                    tick += 1
                t = time.perf_counter()
                try:
                    if with_http:
                        conn.request("GET","/api/tasks?limit=1",headers={"X-DSH-Token": app.state.security.token})
                        reply = conn.getresponse()
                        data = reply.read()
                        assert reply.status==200 and json.loads(data)["tasks"][0]["task_id"] in ids
                    else:
                        with db.connect() as c:
                            c.execute("INSERT INTO rail_events(task_id,kind,data,created_at) "
                                      "VALUES(?, 'load', '{}', CURRENT_TIMESTAMP)",(ids[i],))
                    latencies.append((time.perf_counter()-t)*1000)
                except Exception as exc:
                    errors.append(repr(exc))
                    conn.close()
            return latencies, errors
        finally:
            conn.close()

    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(.025)
        assert server.started
        with ThreadPoolExecutor(max_workers=15) as pool:
            groups = list(pool.map(worker,range(15)))
        elapsed = time.perf_counter()-start[0]
        errors = [e for _,es in groups for e in es]
        times = sorted(x for ts,_ in groups[5:] for x in ts)
        with db.connect() as c:
            writes = c.execute("SELECT count(*) FROM rail_events WHERE kind='load'").fetchone()[0]
        p95 = times[int(len(times)*.95)]
        print(dict(seconds=elapsed,writes=writes,reads=len(times),p95_ms=p95,errors=len(errors),sample=errors[:2]))
        assert not errors and writes==200*seconds and p95<80 and all(t for t,_ in groups)
    finally:
        server.should_exit=True
        thread.join(5)
        sock.close()


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))
