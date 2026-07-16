from __future__ import annotations

import gzip
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

import pytest


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_backup_script_creates_valid_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "live.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        db.execute("INSERT INTO sample VALUES ('preserved')")
        db.commit()

    backup_dir = tmp_path / "backups"
    script = Path(__file__).parents[1] / "scripts" / "backup_sqlite.sh"
    env = os.environ.copy()
    env.update(
        SOURCE_DB=str(source),
        BACKUP_DIR=str(backup_dir),
        RETENTION_DAYS="14",
    )

    subprocess.run(["bash", str(script)], env=env, check=True, text=True)

    archives = list(backup_dir.glob("lpradar-*.db.gz"))
    assert len(archives) == 1
    archive = archives[0]
    checksum_file = archive.with_name(archive.name + ".sha256")
    expected_hash = checksum_file.read_text().split()[0]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == expected_hash
    assert archive.stat().st_mode & 0o077 == 0

    restored = tmp_path / "restored.db"
    with gzip.open(archive, "rb") as compressed, restored.open("wb") as output:
        shutil.copyfileobj(compressed, output)
    with sqlite3.connect(restored) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT value FROM sample").fetchone() == ("preserved",)
