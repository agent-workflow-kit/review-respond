"""The review-bodies documentation (1.x, child 7.6 of #46): the README opt-in section, no stale
"not implemented" banners, and the live-check procedure for V-20 to V-22."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from review_respond import deps
from review_respond.config import load_config

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
INTERFACE = (ROOT / "docs" / "interface.md").read_text()
DESIGN = (ROOT / "docs" / "design.md").read_text()
PLAN = (ROOT / "docs" / "plan.md").read_text()
LIVE_DOC = ROOT / "docs" / "review-bodies-live.md"
LIVE_TEST = (ROOT / "tests" / "test_reviews_live.py").read_text()


def _section(text: str, heading: str, level: str = "##") -> str:
    match = re.search(
        rf"^{level} {re.escape(heading)}\n(.*?)(?=^#{{1,{len(level)}}} |\Z)", text, re.M | re.S
    )
    assert match, heading
    return match.group(1)


def test_the_readme_has_an_opt_in_section_with_every_fact() -> None:
    section = _section(README, "Review bodies")
    needles = (
        "review_bodies.enabled",
        "review_bodies.states",
        "repos.<id>.review_bodies",
        "changes_requested",
        "off by default",
        "no environment variable",
        "forgectl reviews",
        deps.FORGECTL_REVIEWS_MINIMUM,
        "GitLab",
        "minimized",
        "comment_deleted",
        "general comment",
        "does not link back",
        "prompt size",
        "review-only",
        "watermark",
        "delivered",
        "enabled: false",
        "docs/interface.md#review-bodies-1x",
    )
    for needle in needles:
        assert needle in section, needle


def test_the_readme_opt_in_snippet_loads_with_the_real_loader(tmp_path: Path) -> None:
    blocks = re.findall(r"```yaml\n(.*?)```", _section(README, "Review bodies"), re.S)
    assert blocks, "the section shows the config"
    for block in blocks:
        directory = tmp_path / "config"
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        path = directory / "config.yaml"
        path.write_text(block)
        path.chmod(0o600)
        loaded = load_config(path, {})
        assert loaded.config.review_bodies.enabled is True
        assert yaml.safe_load(block)["review_bodies"]["enabled"] is True


def test_the_readme_no_longer_says_review_bodies_are_not_read() -> None:
    assert "Review bodies are not read in 0.x" not in README
    assert "[Review bodies](#review-bodies)" in README


def test_the_interface_and_design_banners_are_gone() -> None:
    assert "Designed, not implemented" not in INTERFACE
    assert "decided (design), not implemented" not in DESIGN
    assert "Review bodies (forgectl `reviews`) are not read in 0.x" not in INTERFACE
    assert "and review bodies are 1.x items too" not in INTERFACE
    assert "review bodies (inline and general comments only)" not in DESIGN


def test_the_v20_to_v22_rows_are_live_not_run_with_the_procedure() -> None:
    assert LIVE_DOC.is_file()
    live = LIVE_DOC.read_text()
    for vid in ("V-20", "V-21", "V-22"):
        row = next(ln for ln in DESIGN.splitlines() if ln.startswith(f"| {vid} |"))
        assert "live (not run)" in row, vid
        assert "review-bodies-live.md" in row, vid
        assert f"## {vid}" in live, vid


def test_the_live_doc_names_the_env_variables_the_live_tests_read() -> None:
    live = LIVE_DOC.read_text()
    variables = set(re.findall(r"REVIEW_RESPOND_LIVE_[A-Z_]+", LIVE_TEST))
    assert len(variables) >= 3
    for name in variables:
        assert name in live, name
    for needle in ("not run in CI", "throwaway", "D-36", "round answers one review body"):
        assert needle in live, needle


def test_the_live_doc_is_linked_and_names_only_placeholder_hosts() -> None:
    assert "docs/review-bodies-live.md" in README
    text = LIVE_DOC.read_text()
    assert "/home/" not in text
    assert "/storage/" not in text
    for host in re.findall(r"https?://([^/\s)`]+)", text):
        assert host == "github.com", host


def test_plan_stage_7_statuses_are_current() -> None:
    stage = _section(PLAN, "Stage 7 (1.x): Review bodies (#46)")
    status = re.search(r"^\*\*Status\*\*: (.*)$", stage, re.M)
    assert status
    assert "Not Started" not in status.group(1)
    for child in ("7.1", "7.2", "7.3", "7.4", "7.5"):
        prefix = f"{child[-1]}. **{child} "
        line = next(ln for ln in stage.splitlines() if ln.startswith(prefix))
        assert "(done, #" in line, child
    line6 = next(ln for ln in stage.splitlines() if ln.startswith("6. **7.6 "))
    assert "live runs" in line6
