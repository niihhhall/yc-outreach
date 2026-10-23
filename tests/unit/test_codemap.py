"""scripts/codemap.py: the committed code map is current and its lines stay compact."""

from __future__ import annotations

from pathlib import Path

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
