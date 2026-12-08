"""Validate a recovery snapshot without modifying live application data."""
import sqlite3
import sys
from pathlib import Path
import re

ROOT = Path(r"C:\Scripts\MyCouchDev-Recovery")

def main():
    if len(sys.argv) != 2:
        raise SystemExit("Supply a recovery snapshot directory")
    snapshot = Path(sys.argv[1]).resolve()
    if snapshot.parent != ROOT.resolve() or not re.fullmatch(r"\d{8}T\d{12}Z", snapshot.name):
        raise RuntimeError("Invalid recovery snapshot directory")
    if not (snapshot / "COMPLETE").is_file():
        raise RuntimeError("Incomplete snapshot")
    for name in ("auditor.db", "auditor-cache.db"):
        source = snapshot / name
        if not source.is_file():
            raise RuntimeError(f"Missing {name}")
        with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError(f"Integrity check failed: {name}")
        print(f"{name}: PASS")
    if not (snapshot / ".pla-secret").is_file() or not (snapshot / ".pla-secret").stat().st_size:
        raise RuntimeError("Missing or empty secret")
    print("Recovery snapshot verification: PASS")

if __name__ == "__main__":
    main()
