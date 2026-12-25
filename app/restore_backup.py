"""Restore a backup into a NEW folder, never over the live data.

    python -m app.restore_backup --date 2026-12-24 --to /restore/2026-12-24 [--only files|db]

Writes the files of the newest good files backup on or before the date under ``<to>/files/<source>/<folder>/<name>``
with ``restored-manifest.json`` beside them, and the database copy (``ledger-app-*.zip``) of that date under
``<to>/db``. The folder must be new or empty. Reads the backup folder the app is set to (``backup_dir`` in Admin,
else ``<DATA_DIR>/backups``); point ``DATA_DIR`` at the live data folder when running outside the container.
"""
from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Restore a backup into a new folder")
    ap.add_argument("--date", required=True, help="YYYY-MM-DD: the newest backup on or before this day")
    ap.add_argument("--to", required=True, help="a new or empty folder to restore into")
    ap.add_argument("--only", choices=["both", "files", "db"], default="both")
    args = ap.parse_args(argv)
    from . import nightly
    try:
        out = nightly.restore(args.date, args.to, args.only)
    except ValueError as exc:
        print(f"not restored: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=1))
    if out["missing"]:
        print(f"{len(out['missing'])} file(s) named in the backup were not in the store", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
