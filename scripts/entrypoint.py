from __future__ import annotations

import gzip
import os
import shutil
import sys
from pathlib import Path


def _restore_db_from_gz_if_missing(data_dir: Path) -> None:
    db_file = data_dir / "hound_robot.db"
    gz_file = data_dir / "hound_robot.db.gz"
    if (not db_file.exists() or db_file.stat().st_size == 0) and gz_file.exists():
        tmp_db = data_dir / "hound_robot.db.restore.tmp"
        with gzip.open(gz_file, "rb") as f_in, tmp_db.open("wb") as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        tmp_db.replace(db_file)


def main() -> None:
    data_dir = Path("/app/data")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "models").mkdir(exist_ok=True)
    (data_dir / "betfair_hist").mkdir(exist_ok=True)
    _restore_db_from_gz_if_missing(data_dir)

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        import pwd

        pw = pwd.getpwnam("appuser")
        for path in [data_dir, *data_dir.rglob("*")]:
            try:
                os.chown(path, pw.pw_uid, pw.pw_gid)
            except OSError:
                pass
        os.environ["HOME"] = pw.pw_dir
        os.environ["USER"] = pw.pw_name
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)

    cmd = sys.argv[1:] or ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
