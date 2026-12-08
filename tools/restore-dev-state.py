"""Prepare verified database recovery copies without touching live data."""
import sys
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
import shutil

ROOT = Path(r"C:\Scripts\MyCouchDev-Recovery")

def main():
    if len(sys.argv) != 2:
        raise SystemExit("Supply a recovery snapshot directory")
    snapshot = Path(sys.argv[1]).resolve()
    subprocess.run([sys.executable, str(Path(__file__).with_name("verify-dev-recovery.py")), str(snapshot)], check=True)
    stage = Path(tempfile.mkdtemp(prefix="prepared-restore-", dir=ROOT))
    try:
        for name in ("auditor.db", "auditor-cache.db"):
            with closing(sqlite3.connect((snapshot / name).as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(stage / name)) as dst:
                    src.backup(dst)
                    if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise RuntimeError(f"Restore validation failed: {name}")
        shutil.copy2(snapshot / ".pla-secret", stage / ".pla-secret")
        (stage / "COMPLETE").write_text("Prepared recovery; live files unchanged\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(stage)
        raise
    print(f"Prepared recovery: {stage}")

if __name__ == "__main__":
    main()
