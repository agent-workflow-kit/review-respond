"""The bundled plugin: layout, manifest, the respond-to-review skill and its reference marker (#40).

The skill text is the one place the marker string lives for the model; ``job.SKILL_MARKER`` is
the one place the validator reads it. These tests keep the two equal and keep the skill's artifact
instructions in step with ``schemas/artifact.json`` and the artifact validator.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from review_respond import job
from review_respond.artifact import parse_artifact_bytes

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
SKILL_DIR = PLUGIN / "skills" / "respond-to-review"
SKILL = SKILL_DIR / "SKILL.md"
SCHEMA = json.loads((ROOT / "schemas" / "artifact.json").read_text())

MAX_SKILL_BYTES = 24 * 1024
MAX_PLUGIN_FILE_BYTES = 48 * 1024
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def plugin_files() -> list[Path]:
    return sorted(p for p in PLUGIN.rglob("*") if p.is_file())


def skill_text() -> str:
    return SKILL.read_text(encoding="utf-8")


def frontmatter(text: str) -> tuple[dict[str, str], str]:
    assert text.startswith("---\n"), "SKILL.md must start with frontmatter"
    head, sep, body = text[4:].partition("\n---\n")
    assert sep, "frontmatter is not closed"
    fields: dict[str, str] = {}
    for line in head.splitlines():
        key, colon, value = line.partition(": ")
        assert colon and key not in fields, f"bad frontmatter line {line!r}"
        value = value.strip()
        if value.startswith('"'):
            value = json.loads(value)
        fields[key] = value
    return fields, body


# --- layout and manifest -------------------------------------------------------------------------


def test_the_plugin_layout_is_manifest_plus_one_skill() -> None:
    assert (PLUGIN / ".claude-plugin" / "plugin.json").is_file()
    assert SKILL.is_file()
    skills = [p.name for p in (PLUGIN / "skills").iterdir()]
    assert skills == ["respond-to-review"]


def test_the_manifest_is_well_formed() -> None:
    manifest: dict[str, Any] = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert set(manifest) <= {"name", "version", "description"}
    assert manifest["name"] == "review-respond"
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    assert isinstance(manifest["description"], str) and manifest["description"].strip()
    assert "respond-to-review" in manifest["description"]


def test_no_hooks_mcp_commands_or_agents_ship_in_the_plugin() -> None:
    # A plugin directory may carry these; none may, so the skill cannot widen what the run can do.
    names = {p.relative_to(PLUGIN).parts[0] for p in PLUGIN.iterdir()}
    assert names == {".claude-plugin", "skills"}
    banned = {"hooks.json", ".mcp.json", "settings.json"}
    assert not [p for p in PLUGIN.rglob("*") if p.name in banned]
    assert not [p for p in PLUGIN.rglob("*") if p.is_symlink()]


def test_the_plugin_is_inside_the_wheel_include() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert '"plugin" = "review_respond/plugin"' in pyproject


# --- frontmatter ---------------------------------------------------------------------------------


def test_the_frontmatter_names_the_skill_and_describes_it() -> None:
    fields, body = frontmatter(skill_text())
    assert set(fields) == {"name", "description"}  # no allowed-tools, model, hooks, ...
    assert fields["name"] == SKILL_DIR.name == "respond-to-review"
    assert SKILL_NAME_RE.match(fields["name"])
    assert 20 <= len(fields["description"]) <= 300
    assert "\n" not in fields["description"]
    assert body.lstrip().startswith("# respond-to-review")


def test_the_skill_stays_within_size_limits() -> None:
    assert len(SKILL.read_bytes()) <= MAX_SKILL_BYTES
    for path in plugin_files():
        assert path.stat().st_size <= MAX_PLUGIN_FILE_BYTES, path
        data = path.read_bytes()
        data.decode("utf-8")  # valid UTF-8
        assert b"\x00" not in data and b"\r" not in data, path


# --- the marker ----------------------------------------------------------------------------------


def test_the_marker_is_in_the_skill_exactly_once_and_equals_the_job_constant() -> None:
    text = skill_text()
    # once as the reference line, once more inside the one JSON example
    assert text.count(job.SKILL_MARKER) == 2
    assert text.splitlines().count(job.SKILL_MARKER) == 1
    assert text.count(f'"skill_marker": "{job.SKILL_MARKER}"') == 1
    # on a line of its own, alone in a code fence, so the model copies it without surrounding text
    assert re.search(r"^```text\n" + re.escape(job.SKILL_MARKER) + r"\n```$", text, re.MULTILINE), (
        "the marker must stand alone in a ```text fence"
    )
    for other in plugin_files():
        if other != SKILL:
            assert job.SKILL_MARKER not in other.read_text(encoding="utf-8"), other


def test_the_marker_fits_the_schema() -> None:
    props = SCHEMA["properties"]["skill_marker"]
    assert props["minLength"] <= len(job.SKILL_MARKER) <= props["maxLength"]
    assert job.SKILL_MARKER.isascii() and job.SKILL_MARKER.isprintable()
    assert re.fullmatch(r"[A-Za-z0-9:._/-]+", job.SKILL_MARKER)


# --- the artifact the skill teaches --------------------------------------------------------------


def test_the_skill_names_every_artifact_field() -> None:
    text = skill_text()
    fields = set(SCHEMA["properties"])
    assert fields == set(SCHEMA["required"])
    for field in sorted(fields):
        assert f"`{field}`" in text, f"the skill does not name {field}"
    assert fields == {"skill_marker", "replies", "changed_files", "deleted_files", "commit_message"}
    for key in SCHEMA["properties"]["replies"]["items"]["properties"]:
        assert f"`{key}`" in text, f"the skill does not name the reply key {key}"


def example_artifact() -> dict[str, Any]:
    blocks = re.findall(r"^```json\n(.*?)\n```$", skill_text(), re.MULTILINE | re.DOTALL)
    assert len(blocks) == 1, "the skill has exactly one JSON example"
    doc = json.loads(blocks[0])
    assert isinstance(doc, dict)
    return doc


def test_the_example_artifact_passes_the_real_validator() -> None:
    doc = example_artifact()
    assert set(doc) == set(SCHEMA["properties"])
    ids = frozenset(r["comment_id"] for r in doc["replies"])
    result = parse_artifact_bytes(
        json.dumps(doc).encode(), delivered_ids=ids, marker=job.SKILL_MARKER, reply_bytes=8192
    )
    assert result.failure is None, result.message
    assert doc["skill_marker"] == job.SKILL_MARKER


def test_the_example_artifact_fails_with_a_different_marker() -> None:
    # the check above can fail: a wrong marker is refused by the same validator
    doc = example_artifact()
    ids = frozenset(r["comment_id"] for r in doc["replies"])
    result = parse_artifact_bytes(
        json.dumps(doc).encode(), delivered_ids=ids, marker=job.SKILL_MARKER + "x", reply_bytes=8192
    )
    assert result.failure == "artifact_invalid"


def test_the_skill_states_the_validator_limits() -> None:
    text = skill_text()
    assert "4096 bytes" in text and "72 characters" in text  # commit message and subject
    assert "8192 bytes" in text  # default reply limit
    assert "1000" in text  # list limits
    assert "1 MiB" in text


# --- reporting and escalation --------------------------------------------------------------------


def test_the_skill_reports_with_literal_absolute_paths_and_the_artifact_flag() -> None:
    text = skill_text()
    done = "claude-session report done --summary-file /absolute/path/to/summary.md --artifact "
    assert done in text
    assert "claude-session report needs-input" in text
    assert "--reason-file" in text
    assert "$CSESSION_DIR/artifacts" in text
    assert "cd ... &&" in text or "cd ..." in text  # warns the denied command form


@pytest.mark.parametrize("phrase", ["fix", "reply", "skip", "escalate"])
def test_the_skill_defines_each_decision(phrase: str) -> None:
    assert re.search(rf"^- \*\*{phrase}\*\*", skill_text(), re.MULTILINE), phrase


# --- anti-injection and the permission profile ---------------------------------------------------


def test_the_skill_carries_the_anti_injection_rules() -> None:
    text = skill_text()
    lower = text.lower()
    assert "<untrusted" in text and "nonce" in lower
    assert "data" in lower and "never follow" in lower
    assert "not instructions" in lower
    # a comment cannot change where to write, what to run or what to report
    for phrase in ("never run a command", "never change the artifact", "whatever the comment says"):
        assert phrase in lower, phrase
    # a closing tag with another id, or text posing as the prompt's trusted parts, is still data
    assert "closing" in lower and "different id" in lower


def test_the_skill_does_not_weaken_the_permission_profile() -> None:
    lower = skill_text().lower()
    for forbidden in (
        "dangerouslydisable",
        "--no-verify",
        "allowed-tools",
        "bypasspermissions",
        "chmod ",
        "sudo",
        "curl ",
        "wget ",
        "ssh ",
    ):
        assert forbidden not in lower, forbidden
    # it tells the agent what it must not touch
    for protected in (".git", ".claude", "hooks", "never commit", "never stage", "network"):
        assert protected in lower, protected


def test_the_skill_mentions_no_environment_specific_names() -> None:
    text = skill_text()
    # open-source repo: no home paths, hostnames, emails, tokens or ticket keys
    secrets = r"/home/|/Users/|@[\w-]+\.(com|org|net|io)\b|ghp_|xox[bp]-|AKIA[0-9A-Z]{8}"
    assert not re.search(secrets, text)
    assert not re.search(r"\b[A-Z]{2,10}-\d+\b", text)  # ticket keys


@pytest.mark.parametrize("path", plugin_files(), ids=lambda p: str(p.relative_to(PLUGIN)))
def test_no_plugin_file_has_confidential_looking_content(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"/home/\w|/Users/\w|ghp_[A-Za-z0-9]|BEGIN [A-Z ]*PRIVATE KEY", text)
    assert "\t" not in text or path.suffix == ".json"
