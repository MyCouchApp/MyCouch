"""Create a verified recovery snapshot while MyCouchDev is stopped."""
import os
import sqlite3
from contextlib import closing
import shutil
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(r"C:\Scripts\MyCouchDev")
DEST = ROOT.parent / "MyCouchDev-Recovery"

def main():
    if os.name != "nt" or Path(__file__).resolve().parent.parent != ROOT.resolve():
        raise RuntimeError("Windows MyCouchDev only")
    if os.environ.get("MYCOUCH_DATA_DIR"):
        raise RuntimeError("Custom data directory requires separate recovery configuration")
    sources = [ROOT / "auditor.db", ROOT / "auditor-cache.db", ROOT / ".pla-secret"]
    for source in sources:
        if not source.is_file():
            raise RuntimeError(f"Missing recovery source: {source.name}")
    DEST.mkdir(exist_ok=True)
    target = DEST / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target.mkdir()
    try:
        for source in sources[:2]:
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(target / source.name)) as dst:
                    src.backup(dst)
                    if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise RuntimeError(f"Integrity check failed: {source.name}")
        shutil.copy2(sources[2], target / sources[2].name)
        (target / "COMPLETE").write_text("Verified SQLite recovery snapshot\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(target)
        raise
    print(target)

if __name__ == "__main__":
    main()
