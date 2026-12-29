"""Phase 1 SQLite acceptance test. Run python -m tests.test_phase1_db for 60 s."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.database import Database


def stress(seconds=60):
    with tempfile.TemporaryDirectory(prefix="mobirail-db-") as tmp:
        db = Database(Path(tmp) / "并发 账本.sqlite")
        with db.connect() as conn:
            conn.execute("CREATE TABLE probe (writer INTEGER PRIMARY KEY, hits INTEGER NOT NULL)")
            conn.executemany("INSERT INTO probe VALUES (?,0)", [(n,) for n in range(5)])
        start = []
        gate = threading.Barrier(15, action=lambda: start.append(time.monotonic()))

        def run(i):
            errors = []
            latency = []
            gate.wait(timeout=10)
            deadline = start[0] + seconds
            prev = 0
            while time.monotonic() < deadline:
                now = time.monotonic()
                try:
                    with db.connect() as con:
                        if i < 5:
                            con.execute("UPDATE probe SET hits=hits+1 WHERE writer=?", (i,))
                        else:
                            count = con.execute("SELECT SUM(hits) FROM probe").fetchone()[0]
                            if count < prev:
                                raise AssertionError("non-monotonic read")
                            prev = count
                except sqlite3.Error as exc:
                    errors.append(str(exc))
                else:
                    latency.append(1000 * (time.monotonic() - now))
            return latency, errors

        with ThreadPoolExecutor(max_workers=15) as pool:
            results = list(pool.map(run, range(15)))
        stats = dict(elapsed_s=round(time.monotonic()-start[0], 3), sqlite=sqlite3.sqlite_version)
        for name, group in (("write", results[:5]), ("read", results[5:])):
            times = sorted(t for lat, _ in group for t in lat)
            stats[name] = dict(count=len(times), p95_ms=round(times[int(.95*len(times))], 3),
                               max_ms=round(max(times), 3), min_per_thread=min(len(lat) for lat,_ in group))
        errors = [msg for _, msgs in results for msg in msgs]
        stats.update(errors=len(errors), examples=errors[:3])
        with db.connect() as con:
            actual = [row[0] for row in con.execute("SELECT hits FROM probe ORDER BY writer")]
            stats["consistent"] = actual == [len(lat) for lat,_ in results[:5]]
            stats["integrity"] = con.execute("PRAGMA integrity_check").fetchone()[0]
        print(json.dumps(stats), flush=True)
        if errors or not stats["consistent"] or stats["integrity"] != "ok" or not all(lat for lat,_ in results):
            raise AssertionError("SQLite stress test failed")


if __name__ == "__main__":
    stress()
