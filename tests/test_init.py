"""Tests for `scry init` — SCRY.md generation and CLAUDE.md ask-first logic."""
from __future__ import annotations

from pathlib import Path

import pytest

from scry.cli import main
from scry.discipline import SCRY_MD


class TestScryMdGeneration:
    def test_scry_md_created_on_init(self, tmp_path: Path) -> None:
        rc = main(["init", str(tmp_path)])
        assert rc == 0
        scry_md = tmp_path / ".scry" / "SCRY.md"
        assert scry_md.exists()
        assert scry_md.read_text(encoding="utf-8") == SCRY_MD

    def test_scry_md_contains_quick_start(self, tmp_path: Path) -> None:
        main(["init", str(tmp_path)])
        content = (tmp_path / ".scry" / "SCRY.md").read_text(encoding="utf-8")
        assert "Quick start" in content
        assert "scry_sql" in content
        assert "scry_mint" in content

    def test_scry_md_contains_discipline_sections(self, tmp_path: Path) -> None:
        main(["init", str(tmp_path)])
        content = (tmp_path / ".scry" / "SCRY.md").read_text(encoding="utf-8")
        assert "## Scry as memory substrate" in content
        assert "## Marker fields are ranking" in content
        assert "## Where agent docs go" in content

    def test_scry_md_contains_agent_root_note(self, tmp_path: Path) -> None:
        """Change 2 from research doc: config.json agent_root note in 'Where agent docs go'."""
        main(["init", str(tmp_path)])
        content = (tmp_path / ".scry" / "SCRY.md").read_text(encoding="utf-8")
        assert "agent_root" in content

    def test_scry_md_regenerated_if_changed(self, tmp_path: Path) -> None:
        """Existing but stale SCRY.md is overwritten on re-init."""
        main(["init", str(tmp_path)])
        scry_md = tmp_path / ".scry" / "SCRY.md"
        scry_md.write_text("stale content", encoding="utf-8")
        rc = main(["init", str(tmp_path)])
        assert rc == 0
        assert scry_md.read_text(encoding="utf-8") == SCRY_MD

    def test_scry_md_preserved_if_current(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """SCRY.md already up-to-date is listed as preserved, not re-created."""
        main(["init", str(tmp_path)])
        capsys.readouterr()  # consume first run output
        rc = main(["init", str(tmp_path)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "already present" in out

    def test_scry_md_not_in_gitignore(self, tmp_path: Path) -> None:
        """SCRY.md should be committable — the local .gitignore only excludes data/ and runtime/."""
        main(["init", str(tmp_path)])
        gitignore = (tmp_path / ".scry" / ".gitignore").read_text(encoding="utf-8")
        assert "SCRY.md" not in gitignore


class TestClaudeMdAppend:
    def test_no_claude_md_no_error(self, tmp_path: Path) -> None:
        """Missing CLAUDE.md does not cause an error — just prints instructions."""
        rc = main(["init", str(tmp_path)])
        assert rc == 0

    def test_yes_flag_appends_when_claude_md_exists(self, tmp_path: Path) -> None:
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# My project\n", encoding="utf-8")
        rc = main(["init", "--yes", str(tmp_path)])
        assert rc == 0
        content = claude_md.read_text(encoding="utf-8")
        assert "@.scry/SCRY.md" in content

    def test_yes_flag_appends_idempotent(self, tmp_path: Path) -> None:
        """Running scry init --yes twice does not duplicate the include line."""
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# My project\n", encoding="utf-8")
        main(["init", "--yes", str(tmp_path)])
        main(["init", "--yes", str(tmp_path)])
        content = claude_md.read_text(encoding="utf-8")
        assert content.count("@.scry/SCRY.md") == 1

    def test_yes_flag_no_claude_md_no_error(self, tmp_path: Path) -> None:
        """--yes with no CLAUDE.md just prints instructions and returns 0."""
        rc = main(["init", "--yes", str(tmp_path)])
        assert rc == 0

    def test_yes_flag_appended_on_newline(self, tmp_path: Path) -> None:
        """Include line always starts on its own line even if CLAUDE.md lacks trailing newline."""
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# My project", encoding="utf-8")  # no trailing \n
        main(["init", "--yes", str(tmp_path)])
        content = claude_md.read_text(encoding="utf-8")
        # The @.scry/SCRY.md must appear as its own line, not glued to preceding text
        assert "\n@.scry/SCRY.md" in content
