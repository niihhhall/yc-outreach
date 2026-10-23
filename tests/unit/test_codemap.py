"""scripts/codemap.py: the committed code map is current and its lines stay compact."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import codemap

ROOT = Path(__file__).resolve().parents[2]
EN, EM = "\u2013", "\u2014"


def test_codemap_is_up_to_date() -> None:
    committed = (ROOT / codemap.OUTPUT).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert committed == codemap.build_map(ROOT), (
        ".kiro/steering/codemap.md is stale; run: uv run python scripts/codemap.py"
    )


def test_generated_map_has_front_matter_and_no_dashes() -> None:
    text = codemap.build_map(ROOT)
    assert text.startswith("---\ninclusion: always\n---\n")
    assert "do not edit by hand" in text
    assert EN not in text
    assert EM not in text


def test_format_module_line_caps_names_and_tests() -> None:
    line = codemap.format_module_line(
        "src/outreach/x.py",
        f"Does a thing {EM} fast.",
        ["A", "A.run", "b", "c", "d", "e", "f"],
        ["test_a.py", "test_b.py", "test_c.py", "test_d.py"],
    )
    assert line == (
        "- `src/outreach/x.py`: Does a thing - fast. API: A, A.run, b, c, d, e, ...."
        " Tests: test_a.py, test_b.py, test_c.py +1."
    )
    assert codemap.format_module_line("src/outreach/y.py", "", [], []) == "- `src/outreach/y.py`"


def test_first_sentence() -> None:
    assert codemap.first_sentence(None) == ""
    assert codemap.first_sentence("Store Protocol.\n\nMore text.") == "Store Protocol."
    assert codemap.first_sentence("Records (e.g. a key). Rest.") == "Records (e.g. a key)."
    assert codemap.first_sentence(f"One {EN} two\nlines. Next.") == "One - two lines."
    long = codemap.first_sentence("word " * 40)
    assert len(long) <= codemap.MAX_SUMMARY
    assert long.endswith("...")


def test_check_mode_exit_codes(tmp_path: Path) -> None:
    out = tmp_path / "codemap.md"
    assert codemap.main(["--output", str(out)], root=ROOT) == 0
    assert codemap.main(["--check", "--output", str(out)], root=ROOT) == 0
    out.write_text("stale\n", encoding="utf-8")
    assert codemap.main(["--check", "--output", str(out)], root=ROOT) == 1
    assert codemap.main(["--check", "--output", str(tmp_path / "missing.md")], root=ROOT) == 1


def test_repo_files_without_git_refuses_instead_of_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(SystemExit, match="refusing to scan"):
        codemap.repo_files(tmp_path)


def test_stem_owner_ignores_ambiguous_stems() -> None:
    mods = ["src/outreach/actions/gate.py", "src/outreach/domain/gate.py", "src/outreach/a/b.py"]
    assert codemap.stem_owner(mods, "gate") is None
    assert codemap.stem_owner(mods, "b") == "src/outreach/a/b.py"
    assert codemap.stem_owner(mods, "nope") is None


def test_missing_fixed_input_gives_clear_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"required file missing: src/outreach/cli\.py"):
        codemap.read_required(tmp_path, codemap.CLI)


def test_relative_output_is_anchored_to_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codemap, "build_map", lambda _root=ROOT: "map\n")
    assert codemap.main(["--output", "out/map.md"], root=tmp_path) == 0
    assert (tmp_path / "out" / "map.md").read_text(encoding="utf-8") == "map\n"


@pytest.mark.parametrize(
    ("content", "error"),
    [(b"def broken(:\n", "SyntaxError"), (b"x = '\xff\xfe'\n", "UnicodeDecodeError")],
)
def test_unparsable_file_exits_with_clear_message(
    tmp_path: Path, content: bytes, error: str
) -> None:
    (tmp_path / "bad.py").write_bytes(content)
    with pytest.raises(SystemExit, match=f"codemap: cannot parse bad.py: {error}"):
        codemap.parse_file(tmp_path, "bad.py")


def test_header_describes_the_real_stale_check() -> None:
    text = codemap.build_map(ROOT)
    assert "a unit test fails when stale" in text
    assert "CI fails when stale" not in text
