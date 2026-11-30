"""Review bodies, child 7.1 (#105): config keys, the release gate, the additive migration and the
two additive output members (design D-31 to D-34, D-40; interface "Review bodies (1.x)")."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError
from pydantic import ValidationError as ModelError

from review_respond import config as config_mod
from review_respond import prstate
from review_respond.config import Config, ConfigError, load_config
from review_respond.handled import CommentRecord
from review_respond.store import MIGRATIONS, SCHEMA_VERSION, Store, migrate, open_state_dir

from .harness import schemas
from .harness.plugin import World
from .harness.sandboxfake import script_kinds
from .test_config import conf, fails, load, run

ROOT = Path(__file__).resolve().parent.parent
REPO = "git.example.test/team/service"
STATES = ("approved", "changes_requested", "commented", "dismissed")
DEFAULT_STATES = ["changes_requested", "commented"]


@pytest.fixture
def released(review_bodies_released: None) -> None:
    """The 7.3 to 7.5 tests use this fixture too: it opens the release gate for one test."""


# ---- the release gate -----------------------------------------------------------------------


def test_the_shipped_default_is_gated() -> None:
    assert config_mod.REVIEW_BODIES_GATED is True


def test_global_enabled_true_is_refused_by_the_shipped_default(tmp_path: Path) -> None:
    message = fails(tmp_path, "review_bodies:\n  enabled: true\n", "review_bodies.enabled")
    assert "not released" in message


def test_repo_enabled_true_is_refused_by_the_shipped_default(tmp_path: Path) -> None:
    fails(
        tmp_path,
        f"repos:\n  {REPO}:\n    review_bodies:\n      enabled: true\n",
        f"repos.{REPO}.review_bodies.enabled",
    )


def test_enabled_false_and_states_are_accepted_by_the_shipped_default(tmp_path: Path) -> None:
    cfg = load(
        tmp_path,
        "review_bodies:\n  enabled: false\n  states: [approved]\n"
        f"repos:\n  {REPO}:\n    review_bodies:\n      enabled: false\n      states: [commented]\n",
    )
    assert cfg.repo_settings(REPO).review_bodies_enabled is False


def test_a_later_file_cannot_launder_enabled_true(tmp_path: Path) -> None:
    # each file is validated alone, so a base file with true is refused even when a drop-in
    # turns it off again (the conservative reading, and the error names the file)
    base = conf(tmp_path, "review_bodies:\n  enabled: true\n")
    drop = tmp_path / "cfg" / "config.d" / "10.yaml"
    drop.parent.mkdir()
    drop.parent.chmod(0o700)
    drop.write_text("review_bodies:\n  enabled: false\n")
    drop.chmod(0o600)
    with pytest.raises(ConfigError) as exc:
        load_config(base, {})
    assert "config.yaml" in str(exc.value) and "review_bodies.enabled" in str(exc.value)


def test_the_gate_error_is_config_invalid_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = conf(tmp_path, "review_bodies:\n  enabled: true\n")
    code, out, _ = run(capsys, "pending", "--json", "--config", str(path))
    body = json.loads(out)
    assert code == 2 and body["error"]["code"] == "config_invalid"
    assert "review_bodies.enabled" in body["error"]["message"]


def test_validate_reports_the_gate_as_a_failed_config_check(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script_kinds(world.fakes)
    path = conf(tmp_path, f"repos:\n  {REPO}:\n    review_bodies:\n      enabled: true\n")
    code, out, _ = run(capsys, "validate", "--json", "--config", str(path))
    doc = json.loads(out)
    assert code == 12 and "error" not in doc
    assert {"name": "config", "ok": False, "code": "config_invalid"} in doc["checks"]


def test_the_test_override_opens_the_gate(tmp_path: Path, released: None) -> None:
    cfg = load(tmp_path, f"repos:\n  {REPO}:\n    review_bodies:\n      enabled: true\n")
    assert cfg.repo_settings(REPO).review_bodies_enabled is True
    assert cfg.repo_settings("git.example.test/other/repo").review_bodies_enabled is False


# ---- keys, defaults and per-key resolution (D-31) -------------------------------------------


def test_defaults() -> None:
    cfg = Config()
    assert cfg.review_bodies.enabled is False
    assert list(cfg.review_bodies.states) == DEFAULT_STATES
    settings = cfg.repo_settings(REPO)
    assert settings.review_bodies_enabled is False
    assert settings.review_bodies_states == tuple(DEFAULT_STATES)


@pytest.mark.parametrize(
    ("global_block", "repo_block", "enabled", "states"),
    [
        ("", "", False, DEFAULT_STATES),
        ("enabled: true", "", True, DEFAULT_STATES),
        ("states: [approved]", "", False, ["approved"]),
        ("enabled: true\n  states: [approved]", "", True, ["approved"]),
        # the repo's key wins, the other key falls back to the global one, then the default
        ("enabled: true", "enabled: false", False, DEFAULT_STATES),
        ("", "enabled: true", True, DEFAULT_STATES),
        ("enabled: true\n  states: [approved]", "states: [dismissed]", True, ["dismissed"]),
        ("states: [approved]", "enabled: true", True, ["approved"]),
        ("enabled: true", "states: [commented, approved]", True, ["commented", "approved"]),
        # an empty repo object replaces nothing
        ("enabled: true\n  states: [approved]", "{}", True, ["approved"]),
    ],
)
def test_per_key_resolution(
    tmp_path: Path,
    released: None,
    global_block: str,
    repo_block: str,
    enabled: bool,
    states: list[str],
) -> None:
    text = ""
    if global_block:
        text += f"review_bodies:\n  {global_block}\n"
    if repo_block == "{}":
        text += f"repos:\n  {REPO}:\n    review_bodies: {{}}\n"
    elif repo_block:
        text += f"repos:\n  {REPO}:\n    review_bodies:\n      {repo_block}\n"
    settings = load(tmp_path, text).repo_settings(REPO)
    assert settings.review_bodies_enabled is enabled
    assert list(settings.review_bodies_states) == states


def test_a_repo_without_an_entry_uses_the_global_keys(tmp_path: Path, released: None) -> None:
    cfg = load(tmp_path, "review_bodies:\n  enabled: true\n  states: [approved]\n")
    settings = cfg.repo_settings("git.example.test/no/entry")
    assert (settings.review_bodies_enabled, settings.review_bodies_states) == (True, ("approved",))


# ---- validation names the key ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("block", "key"),
    [
        ("enabled: 'yes'", "review_bodies.enabled"),
        ("enabled: 1", "review_bodies.enabled"),
        ("enabled: null", "review_bodies.enabled"),
        ("states: []", "review_bodies.states"),
        ("states: [bogus]", "review_bodies.states"),
        ("states: [commented, commented]", "review_bodies.states"),
        ("states: commented", "review_bodies.states"),
        ("states: [1]", "review_bodies.states"),
        ("states: [Commented]", "review_bodies.states"),
        ("states: [' commented']", "review_bodies.states"),
        ("states: null", "review_bodies.states"),
        ("bogus: 1", "review_bodies.bogus"),
    ],
)
def test_global_errors_name_the_key(tmp_path: Path, block: str, key: str) -> None:
    fails(tmp_path, f"review_bodies:\n  {block}\n", key)


@pytest.mark.parametrize(
    ("block", "suffix"),
    [
        ("enabled: 'yes'", "enabled"),
        ("enabled: null", "enabled"),
        ("states: []", "states"),
        ("states: [bogus]", "states"),
        ("states: [approved, approved]", "states"),
        ("states: null", "states"),
        ("bogus: 1", "bogus"),
    ],
)
def test_repo_errors_name_the_key(tmp_path: Path, block: str, suffix: str) -> None:
    fails(
        tmp_path,
        f"repos:\n  {REPO}:\n    review_bodies:\n      {block}\n",
        f"repos.{REPO}.review_bodies.{suffix}",
    )


def test_the_object_itself_may_not_be_null_or_a_scalar(tmp_path: Path) -> None:
    fails(tmp_path, "review_bodies: null\n", "review_bodies")
    fails(tmp_path, "review_bodies: true\n", "review_bodies")
    fails(tmp_path, f"repos:\n  {REPO}:\n    review_bodies: null\n", "review_bodies")


def test_all_four_states_are_accepted() -> None:
    cfg = Config.model_validate({"review_bodies": {"states": list(STATES)}})
    assert tuple(cfg.review_bodies.states) == STATES


# ---- the environment is ignored (D-31) ------------------------------------------------------


def test_the_environment_variables_are_ignored_with_env_ignored(tmp_path: Path) -> None:
    env = {
        "REVIEW_RESPOND_REVIEW_BODIES__ENABLED": "true",
        "REVIEW_RESPOND_REVIEW_BODIES__STATES": "approved",
    }
    loaded = load_config(conf(tmp_path, ""), env)
    assert loaded.config.review_bodies.enabled is False
    assert list(loaded.config.review_bodies.states) == DEFAULT_STATES
    ignored = {(w.code, w.key) for w in loaded.warnings if w.code == "env_ignored"}
    assert ignored == {
        ("env_ignored", "REVIEW_RESPOND_REVIEW_BODIES__ENABLED"),
        ("env_ignored", "REVIEW_RESPOND_REVIEW_BODIES__STATES"),
    }
    messages = " ".join(w.message for w in loaded.warnings)
    assert "config file only" in messages


def test_the_environment_cannot_open_the_gate_or_the_source(tmp_path: Path, released: None) -> None:
    loaded = load_config(conf(tmp_path, ""), {"REVIEW_RESPOND_REVIEW_BODIES__ENABLED": "true"})
    assert loaded.config.repo_settings(REPO).review_bodies_enabled is False


# ---- the example file and the JSON schema ---------------------------------------------------


def test_the_example_config_documents_the_keys_and_loads(tmp_path: Path) -> None:
    text = (ROOT / "config.example.yaml").read_text()
    assert "review_bodies:" in text and text.count("review_bodies") >= 2
    cfg = load(tmp_path, text)
    assert cfg.review_bodies.enabled is False
    assert list(cfg.review_bodies.states) == DEFAULT_STATES


def schema_ok(document: dict[str, Any]) -> bool:
    try:
        schemas.validate("review-respond/config.json", document)
    except ValidationError:
        return False
    return True


def model_ok(document: dict[str, Any]) -> bool:
    try:
        Config.model_validate(document)
    except ModelError:
        return False
    return True


@pytest.mark.parametrize(
    "block",
    [
        {},
        {"enabled": True},
        {"enabled": False},
        {"states": ["approved"]},
        {"states": list(STATES)},
        {"enabled": True, "states": ["dismissed", "commented"]},
        {"enabled": "true"},
        {"enabled": None},
        {"enabled": 1},
        {"states": []},
        {"states": ["approved", "approved"]},
        {"states": ["PENDING"]},
        {"states": [None]},
        {"states": "approved"},
        {"states": None},
        {"extra": 1},
    ],
)
def test_schema_and_model_agree_on_the_new_keys(block: dict[str, Any]) -> None:
    for document in (
        {"review_bodies": block},
        {"repos": {REPO: {"review_bodies": block}}},
    ):
        assert schema_ok(document) == model_ok(document), document


def test_the_schema_carries_the_defaults() -> None:
    schema = json.loads((ROOT / "schemas" / "config.json").read_text())
    top = schema["properties"]["review_bodies"]
    assert top["properties"]["enabled"]["default"] is False
    assert top["properties"]["states"]["default"] == DEFAULT_STATES
    repo = next(iter(schema["properties"]["repos"]["patternProperties"].values()))
    assert set(repo["properties"]["review_bodies"]["properties"]) == {"enabled", "states"}
    assert "default" not in repo["properties"]["review_bodies"]["properties"]["enabled"]


# ---- the additive migration (D-33, D-34) ----------------------------------------------------


def test_the_schema_version_names_the_review_bodies_migration() -> None:
    assert SCHEMA_VERSION == len(MIGRATIONS) == 13
    sql = " ".join(MIGRATIONS[12])
    assert "REBUILD" not in sql.upper() and "DROP" not in sql.upper()
    assert "RENAME" not in sql.upper()


def old_database(path: Path) -> None:
    """A 0.x database (schema version 12) with a PR and comments, as 0.x wrote them."""
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        assert migrate(conn, MIGRATIONS[:12]) == 12
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO prs (pr, digest, host, repo, number, host_state, head_sha, head_ref,"
            " is_fork, base_ref, created_at, updated_at, comment_count)"
            " VALUES (?, 'd1', 'git.example.test', ?, 7, 'open', ?, 'feat/x', 0, 'main', 't', 't',"
            " 2)",
            (f"{REPO}#7", REPO, "a" * 40),
        )
        for index, resolved in ((1, 0), (2, 1)):
            conn.execute(
                "INSERT INTO comments (pr, comment_id, thread_id, author_id, author_login,"
                " created_at, host_updated_at, body_sha256, body_file, body_bytes, first_seen_at,"
                " body_seen_at, state, eligible, reason, thread_resolved, path, line)"
                " VALUES (?, ?, ?, 'acct', 'rev', 't', 't', ?, 'f', 5, 1.0, 2.0, 'unhandled',"
                " ?, ?, ?, 'a.py', 3)",
                (
                    f"{REPO}#7",
                    f"gh:rc:c{index}",
                    f"gh:rt:t{index}",
                    "b" * 64,
                    1 - resolved,
                    "resolved" if resolved else None,
                    resolved,
                ),
            )
    finally:
        conn.close()


def test_migration_up_from_0x_keeps_rows_and_adds_the_columns(tmp_path: Path) -> None:
    sdir = tmp_path / "state" / "review-respond"
    open_state_dir(sdir)
    old_database(sdir / "state.db")
    (sdir / "state.db").chmod(0o600)
    with Store.open(open_state_dir(sdir), write=True) as db:
        assert db.schema_version == SCHEMA_VERSION
        rows = db.conn.execute(
            "SELECT comment_id, thread_id, state, eligible, reason, path, line, kind,"
            " review_state, review_id FROM comments ORDER BY comment_id"
        ).fetchall()
        assert rows == [
            ("gh:rc:c1", "gh:rt:t1", "unhandled", 1, None, "a.py", 3, "comment", None, None),
            ("gh:rc:c2", "gh:rt:t2", "unhandled", 0, "resolved", "a.py", 3, "comment", None, None),
        ]
        pr = db.conn.execute("SELECT comment_count, review_records_current FROM prs").fetchone()
        assert pr == (2, 0)
        assert db.conn.execute("SELECT count(*) FROM review_bodies_since").fetchone() == (0,)


def test_the_new_table_is_keyed_by_repo_and_checked(tmp_path: Path) -> None:
    with Store.open(open_state_dir(tmp_path / "s"), write=True) as db:
        db.conn.execute("INSERT INTO review_bodies_since (repo, since) VALUES (?, 12.5)", (REPO,))
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute(
                "INSERT INTO review_bodies_since (repo, since) VALUES (?, 1.0)", (REPO,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute("INSERT INTO review_bodies_since (repo, since) VALUES (NULL, 1.0)")
        db.conn.rollback()


def insert_review(db: Store, **over: Any) -> None:
    db.conn.execute(
        "INSERT INTO prs (pr, digest, host, repo, number, host_state, head_sha, head_ref, is_fork,"
        " base_ref, created_at, updated_at) VALUES ('p#1', 'd', 'h', 'r', 1, 'open', ?, 'x', 0,"
        " 'main', 't', 't')",
        ("a" * 40,),
    )
    row: dict[str, Any] = {
        "pr": "p#1", "comment_id": "gh:r:R1", "thread_id": "", "created_at": "t",
        "host_updated_at": "t", "body_sha256": "c" * 64, "body_bytes": 1, "first_seen_at": 1.0,
        "body_seen_at": 1.0, "state": "unhandled", "eligible": 1, "thread_resolved": 0,
        "kind": "review", "review_state": "commented",
    }  # fmt: skip
    row.update(over)
    cols = ", ".join(row)
    db.conn.execute(
        f"INSERT INTO comments ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
    )


def test_a_review_record_stores_the_empty_thread_id(tmp_path: Path) -> None:
    with Store.open(open_state_dir(tmp_path / "s"), write=True) as db:
        insert_review(db)
        assert db.conn.execute("SELECT thread_id, kind, review_state FROM comments").fetchone() == (
            "",
            "review",
            "commented",
        )


@pytest.mark.parametrize("over", [{"kind": "bogus"}, {"review_state": "pending"}])
def test_kind_and_review_state_are_closed_sets(tmp_path: Path, over: dict[str, Any]) -> None:
    with Store.open(open_state_dir(tmp_path / "s"), write=True) as db:
        with pytest.raises(sqlite3.IntegrityError):
            insert_review(db, **over)
        db.conn.rollback()


def test_review_state_may_only_hold_the_four_states(tmp_path: Path) -> None:
    for index, state in enumerate(STATES):
        with Store.open(open_state_dir(tmp_path / f"s{index}"), write=True) as db:
            insert_review(db, review_state=state)


# ---- output: kind, review_state, thread_id null (D-32, D-40) ---------------------------------


def record(**over: Any) -> CommentRecord:
    fields: dict[str, Any] = dict(
        pr="p#1", id="gh:rc:c1", thread_id="gh:rt:t1", author_id="a", author_login="l",
        created_at="t", host_updated_at="t", body_sha256="c" * 64, body_file="f", body_bytes=1,
        first_seen_at=1.0, body_seen_at=1.0, state="unhandled", round=None,
        delivered_sha256=None, delivered_from=None, handled_sha256=None, handled_reason=None,
        edited=False, eligible=True, reason=None, thread_resolved=False, outdated=None,
        path=None, line=None, reply_to=None, rev=0, kind="comment", review_state=None,
        review_id=None,
    )  # fmt: skip
    fields.update(over)
    return CommentRecord(**fields)


class _Body:
    text = "text"
    truncated = False
    original_bytes = 4


@pytest.fixture
def body_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prstate, "stored_body", lambda *a, **k: _Body())


def test_a_comment_prints_kind_comment_and_a_null_review_state(body_stub: None) -> None:
    out = prstate.comment_object(None, record())  # type: ignore[arg-type]
    assert (out["kind"], out["review_state"], out["thread_id"]) == ("comment", None, "gh:rt:t1")
    _validate_record(out)


def test_a_review_prints_its_state_and_a_null_thread(body_stub: None) -> None:
    out = prstate.comment_object(
        None,  # type: ignore[arg-type]
        record(id="gh:r:R1", thread_id="", kind="review", review_state="dismissed"),
    )
    assert (out["kind"], out["review_state"], out["thread_id"]) == ("review", "dismissed", None)
    _validate_record(out)


def test_review_id_is_stored_but_not_printed(body_stub: None) -> None:
    out = prstate.comment_object(None, record(review_id="gh:r:R9"))  # type: ignore[arg-type]
    assert "review_id" not in out


def _validate_record(doc: dict[str, Any]) -> None:
    from jsonschema import Draft202012Validator

    ref = {"$ref": "review-respond/defs.json#/$defs/comment_record"}
    Draft202012Validator(ref, registry=schemas.registry()).validate(doc)


def _comment_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "id": "gh:rc:c1", "author_id": "a", "eligible": True, "reason": None,
        "state": "unhandled", "delivered_sha256": None, "delivered_from": None,
        "handled_reason": None, "first_seen_at": "2023-11-14T22:13:20.000000Z", "edited": False,
        "thread_id": "gh:rt:t1", "path": None, "line": None, "body": "b", "kind": "comment",
        "review_state": None,
    }  # fmt: skip
    doc.update(over)
    return doc


def test_the_schema_requires_exactly_the_two_new_members() -> None:
    _validate_record(_comment_doc())
    for missing in ("kind", "review_state"):
        doc = _comment_doc()
        del doc[missing]
        with pytest.raises(ValidationError):
            _validate_record(doc)
    with pytest.raises(ValidationError):
        _validate_record(_comment_doc(review_id="x"))


@pytest.mark.parametrize("state", [*STATES, None])
def test_schema_review_state_values(state: str | None) -> None:
    _validate_record(_comment_doc(review_state=state))


@pytest.mark.parametrize("over", [{"kind": "other"}, {"kind": None}, {"review_state": "pending"}])
def test_schema_refuses_bad_kind_and_state(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _validate_record(_comment_doc(**over))


@pytest.mark.parametrize("reason", ["review_state", "empty_body", "minimized", "own"])
def test_schema_ineligible_reasons(reason: str) -> None:
    _validate_record(_comment_doc(eligible=False, reason=reason))


def test_a_review_record_validates_with_a_null_thread() -> None:
    _validate_record(
        _comment_doc(id="gh:r:R1", kind="review", review_state="commented", thread_id=None)
    )


def test_the_schema_reasons_hold_the_code_reasons_and_the_two_new_ones() -> None:
    from review_respond.eligibility import REASONS

    schema = json.loads((ROOT / "schemas" / "defs.json").read_text())
    enum = set(schema["$defs"]["ineligible_reason"]["enum"])
    assert enum == set(REASONS) | {"review_state", "empty_body"}  # TODO(#107): produced there


def test_defaults_do_not_change_the_config_hash(tmp_path: Path) -> None:
    plain = load(tmp_path, "")
    explicit = load(
        tmp_path,
        "review_bodies:\n  enabled: false\n  states: [changes_requested, commented]\n"
        f"repos:\n  {REPO}:\n    review_bodies: {{}}\n",
    )
    assert "review_bodies" not in plain.canonical()
    assert "review_bodies" not in explicit.canonical()["repos"][REPO]
    assert explicit.canonical().get("review_bodies") is None


def test_a_non_default_value_changes_the_hash(tmp_path: Path) -> None:
    assert load(tmp_path, "review_bodies:\n  states: [approved]\n").sha256() != Config().sha256()
    text = f"repos:\n  {REPO}:\n    review_bodies:\n      enabled: false\n"
    assert load(tmp_path, text).sha256() != load(tmp_path, f"repos:\n  {REPO}: {{}}\n").sha256()
