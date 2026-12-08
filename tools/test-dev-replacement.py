import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(r"C:\Scripts\MyCouchDev-Recovery")

def replace_databases(live, prepared, failed):
    names = ("auditor.db", "auditor-cache.db")
    for name in names:
        with closing(sqlite3.connect((prepared / name).as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Invalid replacement: " + name)
    failed.mkdir()
    for name in names:
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = live / (name + suffix)
            if path.exists():
                os.replace(path, failed / path.name)
        os.replace(prepared / name, live / name)

def make_db(path, value):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE test (value TEXT)")
        db.execute("INSERT INTO test VALUES (?)", (value,))
        db.commit()

def check(path, value):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT value FROM test").fetchone() == (value,)

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="replacement-test-", dir=ROOT) as tmp:
        root = Path(tmp)
        live, prepared, failed = (root / n for n in ("live", "prepared", "failed"))
        live.mkdir()
        prepared.mkdir()
        for name in ("auditor.db", "auditor-cache.db"):
            make_db(live / name, "failed")
            make_db(prepared / name, "recovered")
            (live / (name + "-journal")).write_bytes(b"test journal")
        replace_databases(live, prepared, failed)
        for name in ("auditor.db", "auditor-cache.db"):
            assert not (live / (name + "-journal")).exists()
            assert (failed / (name + "-journal")).read_bytes() == b"test journal"
            (failed / (name + "-journal")).unlink()
            check(live / name, "recovered")
            check(failed / name, "failed")
            print(name + ": replacement and preservation PASS")
    print("Isolated replacement test: PASS")
