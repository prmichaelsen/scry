"""[scope.body_large]: a named set of files may exceed the 128 KB body cap."""

from __future__ import annotations

from pathlib import Path

from scry.config import get_body_config
from scry.service.surface import _should_index_body

BIG = "def needle():\n    pass\n" * 8000  # ~184 KB


def _project(tmp_path: Path, extra: str) -> Path:
    scry = tmp_path / ".scry"
    scry.mkdir()
    (scry / "config.toml").write_text(
        'body_mode = "scoped"\n[scope.body]\ninclude = ["lib/**", "other/**"]\n' + extra
    )
    return tmp_path


def _indexed(root: Path, rel: str, body: str = BIG) -> bool:
    return _should_index_body(root / rel, rel, body, get_body_config(root))


def test_without_the_table_the_cap_stays_128kb(tmp_path: Path) -> None:
    root = _project(tmp_path, "")
    assert not _indexed(root, "lib/app.py")
    assert _indexed(root, "lib/app.py", "def needle():\n    pass\n")


def test_named_files_may_be_larger_up_to_max_kb(tmp_path: Path) -> None:
    root = _project(tmp_path, '[scope.body_large]\ninclude = ["lib/**"]\nmax_kb = 1024\n')
    assert _indexed(root, "lib/app.py")
    assert not _indexed(root, "other/app.py")
    assert not _indexed(root, "lib/huge.py", BIG * 8)
    # the large list never widens [scope.body]
    assert not _indexed(root, "elsewhere/app.py")
