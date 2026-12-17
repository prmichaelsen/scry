# <!-- @scry.entry
# id: code.test-shm-unlink-guard~bb521cda
# kind: code
# status: active
# weight: 0.6
# tags: ["topic:scry", "scry", "topic:daemon", "daemon", "topic:wal", "wal", "shm", "sigbus"]
# summary: >
#   Tests that the scry daemon unlinks the WAL-index (-shm) only when no other process holds it,
#   at startup, at stop() and on write-connection reconnect. Also: shm unlink guard,
#   _unlink_shm_if_unshared, wal-index cross-wired, daemon restart corrupts project.db.
# rationale: Unconditional shm unlinks under live openers split the wal-index and end in SIGBUS.
# applies: changing daemon stop or startup, touching -shm handling, debugging Bus error in the daemon
# seeded_questions:
#   - "does the daemon delete project.db-shm while another process has it open"
# @scry.entry.end -->
"""The daemon must not unlink the wal-index while another process holds it."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from scry.daemon import server as srv


def test_unshared_shm_is_unlinked(tmp_path: Path) -> None:
    shm = tmp_path / "project.db-shm"
    shm.write_bytes(b"\0" * 32768)
    assert srv._unlink_shm_if_unshared(shm) is True
    assert not shm.exists()


def test_absent_shm_is_fine(tmp_path: Path) -> None:
    assert srv._unlink_shm_if_unshared(tmp_path / "project.db-shm") is True


def test_shm_held_by_another_process_is_left_in_place(tmp_path: Path) -> None:
    shm = tmp_path / "project.db-shm"
    shm.write_bytes(b"\0" * 32768)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time;f=open(sys.argv[1],'rb');print('up',flush=True);time.sleep(30)",
            str(shm),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "up"
        assert srv._unlink_shm_if_unshared(shm) is False
        assert shm.exists()
    finally:
        holder.kill()
        holder.wait()
    deadline = time.time() + 5
    while time.time() < deadline and srv._shm_has_other_openers(shm):
        time.sleep(0.05)
    assert srv._unlink_shm_if_unshared(shm) is True
    assert not shm.exists()


def test_no_unconditional_shm_unlink_remains() -> None:
    src = Path(srv.__file__).read_text()
    assert src.count("shm_path.unlink(") == 1  # only inside the guarded helper


def test_holder_found_through_a_symlinked_data_dir(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    shm = real / "project.db-shm"
    shm.write_bytes(b"\0" * 32768)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time;f=open(sys.argv[1],'rb');print('up',flush=True);time.sleep(30)",
            str(shm),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "up"
        # the daemon is configured with the symlinked path; /proc shows the real one
        assert srv._shm_has_other_openers(link / "project.db-shm") is True
        assert srv._unlink_shm_if_unshared(link / "project.db-shm") is False
        assert shm.exists()
    finally:
        holder.kill()
        holder.wait()


def test_reindex_never_opens_sqlite_files(tmp_path: Path, monkeypatch) -> None:
    """Opening scry's own -shm/-wal drops the daemon's POSIX locks (SIGBUS)."""
    import sqlite3

    from scry.service import surface

    opened: list[str] = []
    real_open = Path.open

    def spy(self, *a, **kw):
        opened.append(self.name)
        return real_open(self, *a, **kw)

    conn = sqlite3.connect(":memory:")
    names = ("project.db-shm", "project.db-wal", "x.db-journal", "a.sqlite", "b.db")
    for name in names:
        (tmp_path / name).write_bytes(b"\0" * 64)
    monkeypatch.setattr(Path, "open", spy)
    for name in names:
        f = tmp_path / name
        res = surface.reindex_file(conn, f, tmp_path)
        assert res is not None
    assert opened == []
    assert surface.is_sqlite_file(tmp_path / "project.db-shm")
    assert not surface.is_sqlite_file(tmp_path / "notes.md")
