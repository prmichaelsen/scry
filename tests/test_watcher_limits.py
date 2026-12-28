import sqlite3
import sys
import threading
import time
from unittest.mock import Mock

import pytest
from watchdog.events import FileDeletedEvent, FileMovedEvent

from scry.config import get_scry_dir
from scry.service.migration import run_migrations
from scry.service.watcher import ScryWatcher, _Debouncer, _Handler


def test_ignore_rules_and_db_deletes(tmp_path):
    (tmp_path / "agent").mkdir()
    watcher = ScryWatcher(tmp_path, tmp_path / "project.db")
    handler = _Handler(watcher)
    watcher.debounce_modify = Mock()
    watcher.debounce_delete = Mock()
    handler.on_deleted(FileDeletedEvent(str(tmp_path / "project.db-wal")))
    watcher.debounce_delete.assert_not_called()
    rules = tmp_path / ".gitignore"
    rules.write_text("/state/\n*.log\n!keep.log\n")
    assert handler._excluded(str(tmp_path / "state" / "disk"))
    assert not handler._excluded(str(tmp_path / "keep.log"))
    (tmp_path / "agent" / ".gitignore").write_text("generated/\n")
    assert handler._excluded(str(tmp_path / "agent/generated/file"))
    handler.on_moved(FileMovedEvent(str(tmp_path / "source.md"), str(tmp_path / "out.log")))
    watcher.debounce_delete.assert_called_once_with(str(tmp_path / "source.md"))
    watcher.debounce_modify.assert_not_called()
    rules.write_text("")
    assert not handler._excluded(str(tmp_path / "out.log"))


def test_burst_uses_one_scheduler(monkeypatch):
    started = []
    start = threading.Thread.start

    def record(thread):
        started.append(thread)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", record)
    debounce = _Debouncer(10000, lambda: None)
    try:
        for i in range(40):
            debounce.trigger(str(i))
        assert len(started) == 1
    finally:
        debounce.shutdown()
    assert not started[0].is_alive()


def test_burst_delivers_each_latest_value_once():
    received = []
    done = threading.Event()

    def record(value):
        received.append(value)
        if len(received) == 40:
            done.set()

    debounce = _Debouncer(50, record)
    try:
        debounce.trigger("0", -1)
        for i in range(40):
            debounce.trigger(str(i), i)
        assert done.wait(3)
    finally:
        debounce.shutdown()
    assert received == list(range(40))


def test_failed_thread_start_is_retried(monkeypatch):
    received = []
    done = threading.Event()

    def record(value):
        received.append(value)
        if len(received) == 2:
            done.set()

    debounce = _Debouncer(10, record)
    start = threading.Thread.start

    def fail(thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail)
    debounce.trigger("a", "a")
    monkeypatch.setattr(threading.Thread, "start", start)
    debounce.trigger("b", "b")
    assert done.wait(3)
    debounce.shutdown()
    assert received == ["a", "b"]


def test_failed_start_does_not_break_shutdown(monkeypatch):
    debounce = _Debouncer(10, Mock())
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError))
    debounce.trigger("a")
    debounce.shutdown()


def test_broken_stderr_does_not_stop_delivery(monkeypatch):
    done = threading.Event()

    def callback(value):
        if value == "bad":
            raise PermissionError(value)
        done.set()

    monkeypatch.setattr("sys.stderr", Mock(write=Mock(side_effect=BrokenPipeError)))
    debounce = _Debouncer(10, callback)
    debounce.trigger("bad", "bad")
    debounce.trigger("good", "good")
    assert done.wait(3)
    debounce.shutdown()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_dead_worker_is_replaced():
    done = threading.Event()
    debounce = _Debouncer(10, lambda value: sys.exit() if value == "die" else done.set())
    debounce.trigger("die", "die")
    worker = debounce._worker
    if worker is not None:
        worker.join(3)
    debounce.trigger("ok", "ok")
    assert done.wait(3)
    debounce.shutdown()


def test_shutdown_does_not_wait_for_a_stuck_callback(monkeypatch):
    monkeypatch.setattr("scry.service.watcher._DEBOUNCER_JOIN_S", 0.1)
    entered, release = threading.Event(), threading.Event()

    def stuck():
        entered.set()
        release.wait(10)

    debounce = _Debouncer(1, stuck)
    debounce.trigger("a")
    assert entered.wait(3)
    began = time.monotonic()
    debounce.shutdown()
    assert time.monotonic() - began < 2
    release.set()


def make_handler(root, config="", **kwargs):
    if config:
        path = get_scry_dir(root) / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config)
    watcher = ScryWatcher(root, root / "project.db", **kwargs)
    watcher.debounce_modify = Mock()
    watcher.debounce_delete = Mock()
    return _Handler(watcher)


def test_opted_in_trees_win_over_gitignore(tmp_path):
    child = tmp_path / "agent/projects/foo"
    child.mkdir(parents=True)
    (child / ".gitignore").write_text("skip/\n")
    (tmp_path / ".gitignore").write_text("agent/projects/\nagent/runtime/\n")
    handler = make_handler(
        tmp_path,
        '[watch]\nscan_project_dirs = ["agent/projects"]\n',
        track_tree_dirs=frozenset({"agent/runtime/tracks"}),
    )
    assert handler.watcher._project_dirs == {"agent/projects"}

    def excluded(rel, is_directory=False):
        return handler._excluded(str(tmp_path / rel), is_directory)

    assert not excluded("agent/projects/foo/doc.md")
    assert not excluded("agent/projects/foo", True)
    assert not excluded("agent/projects", True)
    assert excluded("agent/projects/foo/skip/doc.md")
    assert excluded("agent/projects/loose.md")
    assert not excluded("agent/runtime/tracks/main/wake.md")
    assert not excluded("agent/runtime/tracks/main", True)
    assert not excluded("agent/runtime", True)
    assert excluded("agent/runtime/other.md")


def test_symlink_to_directory_is_not_ignored(tmp_path):
    (tmp_path / "root/agent/projects").mkdir(parents=True)
    (tmp_path / "ext").mkdir()
    root = tmp_path / "root"
    (root / ".gitignore").write_text("link\n")
    (root / "agent/projects/link").symlink_to(tmp_path / "ext")
    assert not make_handler(root)._excluded(str(root / "agent/projects/link"))


def test_delete_and_move_of_a_now_ignored_file(tmp_path):
    (tmp_path / ".gitignore").write_text("notes/\n")
    handler = make_handler(tmp_path)
    path = str(tmp_path / "notes/a.md")
    handler.on_deleted(FileDeletedEvent(path))
    handler.on_moved(FileMovedEvent(path, "/elsewhere/a.md"))
    assert handler.watcher.debounce_delete.call_count == 2


def test_ignore_change_during_cooldown_is_kept(tmp_path):
    watcher = ScryWatcher(tmp_path, tmp_path / "project.db")
    watcher.is_primary = True
    watcher._last_rescan_time = time.monotonic()
    watcher._rescan_for_ignore_rules()
    try:
        assert watcher._write_queue.empty()
        assert watcher._ignore_timer is not None
        assert watcher._ignore_timer.interval > 20
    finally:
        watcher._ignore_timer.cancel()


def _wait_for(check, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.skipif(sys.platform != "linux", reason="inotify")
def test_unignoring_indexes_and_watches(tmp_path):
    root = tmp_path
    (root / "agent").mkdir()
    (root / ".gitignore").write_text("out*\n!out*/\nnotes/\n")
    db = root / "project.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    run_migrations(conn=conn)

    def indexed(rel):
        return conn.execute(
            "SELECT 1 FROM scry__file WHERE path = ?", (rel,)
        ).fetchone() is not None

    watcher = ScryWatcher(root, db, debounce_ms=20)
    watcher.start(run_cold_scan=False)
    try:
        (root / "agent/new/output").mkdir(parents=True)
        (root / "agent/new/notes/deep").mkdir(parents=True)
        watched = watcher._observer._path_to_wd
        assert _wait_for(lambda: str(root / "agent/new/output") in watched)
        assert str(root / "agent/new/notes") not in watched
        (root / "agent/new/output/doc.md").write_text("doc")
        (root / "agent/new/notes/a.md").write_text("a")
        assert _wait_for(lambda: indexed("agent/new/output/doc.md"))
        assert not indexed("agent/new/notes/a.md")
        (root / ".gitignore").write_text("")
        assert _wait_for(lambda: indexed("agent/new/notes/a.md"))
        (root / "agent/new/notes/deep/b.md").write_text("b")
        assert _wait_for(lambda: indexed("agent/new/notes/deep/b.md"))
    finally:
        watcher.stop()
        conn.close()
