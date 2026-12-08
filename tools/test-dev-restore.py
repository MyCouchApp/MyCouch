"""Rehearse recovery without replacing live databases."""
import sqlite3
from contextlib import closing
import sys
import tempfile
from pathlib import Path
import subprocess

ROOT = Path(r"C:\Scripts\MyCouchDev-Recovery")

def main():
    if len(sys.argv) != 2:
        raise SystemExit("Supply a recovery snapshot directory")
    snapshot = Path(sys.argv[1]).resolve()
    subprocess.run([sys.executable, str(Path(__file__).with_name("verify-dev-recovery.py")), str(snapshot)], check=True)
    with tempfile.TemporaryDirectory(prefix="restore-test-", dir=ROOT) as folder:
        for name in ("auditor.db", "auditor-cache.db"):
            with closing(sqlite3.connect((snapshot / name).as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(Path(folder) / name)) as dst:
                    src.backup(dst)
                    if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise RuntimeError(f"Restore failed: {name}")
                    print(f"{name}: restore PASS")
    print("Isolated restore rehearsal: PASS")

if __name__ == "__main__":
    main()

