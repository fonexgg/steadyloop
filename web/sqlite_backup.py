#!/usr/bin/env python3
"""Consistent online SQLite backup helper with integrity verification and rotation."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import sys


TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _cleanup_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def backup_sqlite(db_path, out_dir, tag="manual", keep=15):
    src = Path(db_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"SQLite database not found: {src}")

    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)

    safe_tag = TAG_RE.sub("-", (tag or "manual").strip()).strip("-")[:48] or "manual"
    tag_part = safe_tag if safe_tag.startswith("pre-") else f"pre-{safe_tag}"
    stamp = datetime.now().strftime("%d.%m.%Y-%H.%M.%S")
    final_path = dest_dir / f"{src.name}.{tag_part}-{stamp}.bak"
    tmp_path = dest_dir / f".{final_path.name}.tmp"

    old_umask = os.umask(0o077)
    try:
        src_conn = sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            # Materialize a standalone rollback-journal file so no -wal/-shm sidecars linger.
            dst_conn.execute("PRAGMA journal_mode=DELETE").fetchall()
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()

        # Verify backup integrity before promoting into place.
        chk_conn = sqlite3.connect(f"{tmp_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
        try:
            rows = chk_conn.execute("PRAGMA integrity_check").fetchall()
        finally:
            chk_conn.close()
        if rows != [("ok",)]:
            tmp_path.unlink(missing_ok=True)
            _cleanup_sidecars(tmp_path)
            raise RuntimeError(f"backup integrity_check failed: {rows[:3]}")

        _cleanup_sidecars(tmp_path)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, final_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        _cleanup_sidecars(tmp_path)
        raise
    finally:
        os.umask(old_umask)

    # Prune oldest backups beyond `keep`.
    if keep > 0:
        existing = sorted(
            (p for p in dest_dir.glob(f"{src.name}.pre-*.bak") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in existing[keep:]:
            stale.unlink(missing_ok=True)

    return {
        "ok": True,
        "source": str(src),
        "backup_path": str(final_path),
        "bytes": final_path.stat().st_size,
        "integrity": "ok",
    }


def main():
    parser = argparse.ArgumentParser(description="Online SQLite backup with integrity check")
    parser.add_argument("--db", required=True, help="Path to source SQLite database")
    parser.add_argument("--out-dir", required=True, help="Directory to store verified backups")
    parser.add_argument("--tag", default="deploy", help="Short tag (e.g. target commit SHA)")
    parser.add_argument("--keep", type=int, default=15, help="Number of recent backups to retain")
    args = parser.parse_args()
    try:
        result = backup_sqlite(args.db, args.out_dir, tag=args.tag, keep=args.keep)
        print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
