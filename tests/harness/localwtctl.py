"""An in-process wtctl that does what the pinned interface says for the three commands the diff
stage uses (``create --throwaway``, ``extract``, ``remove``), on real directories and real git.

The scripted process fakes (``tests/fakebin``) only print canned answers; the diff stage needs the
files to actually move, so its tests use this double through the same ``Wtctl`` method names and
``Result`` type. Every answer is validated against the pinned wtctl schemas.

UNVERIFIED against a real wtctl (listed for #5 and #42): the extraction rules below are written
from wtctl's interface (Extraction rules) at the pinned version, not observed: the order and
wording of per-path errors (one error per path, the first problem only: validation,
``git_component``, ``duplicate``, then source, then destination), ``dest_conflict`` for a
destination that is not a regular file, the mode rules (an existing file keeps its mode minus
setuid, setgid and sticky; a new file is 0644), the 1 MiB file limit and the all-or-nothing
validation. Not modelled at all:
the limits ``max_files`` (1000), ``max_total_bytes`` (50 MiB) and ``--max-size``, ``in_use``
(exit 20), the error code of a symlinked intermediate component, mode 0755 of created
directories, the random name of the temporary file, the content of ``create`` against the remote
ref (the double commits what the test gives it) and a reused clean record. ``git_component`` knows
only the plain ``.git`` aliases (case, trailing dots and spaces, ``git~<n>``), not the HFS and NTFS
ignorable code points, and ``duplicate`` folds with NFC and casefold only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from review_respond.artifact import path_problem
from review_respond.gateway import Result
from tests.harness import schemas
from tests.harness.plugin import World
from tests.harness.throwaways import record as wt_record
from tests.harness.throwaways import removed as removed_doc
from tests.hgit_support import plain_git

MAX_FILE_BYTES = 1024 * 1024


def _result(doc: dict[str, Any], code: int = 0) -> Result:
    return Result(argv=("wtctl",), returncode=code, stdout=json.dumps(doc), stderr="", json=doc)


def _error(code: str, exit_code: int, message: str, **extra: Any) -> Result:
    doc = {"error": {"code": code, "message": message, **extra}}
    schemas.validate("wtctl/cli/error.json", doc)
    return _result(doc, exit_code)


_B32 = "abcdefghijklmnopqrstuvwxyz234567"


def _clean_id(n: int) -> str:
    """``wt-cleanaa2`` for the first checkout, then ``wt-cleanaa3`` ...; always ``wt-`` and 8
    characters of ``[a-z2-7]`` (the real id alphabet), however many are made."""
    k = n - 1
    return f"wt-cleana{_B32[(k // 6) % 32]}{'234567'[k % 6]}"


_GIT_ALIAS = re.compile(r"(\.git|git~[0-9]+)")


def _git_component(rel: str) -> bool:
    return any(_GIT_ALIAS.fullmatch(c.casefold().rstrip(". ")) for c in rel.split("/"))


def _folded(rel: str) -> str:
    return unicodedata.normalize("NFC", rel).casefold().rstrip(". ")


def _split(raw: bytes) -> list[str]:
    sep = b"\0" if b"\0" in raw else b"\n"
    return [p.decode("utf-8", "replace") for p in raw.split(sep) if p]


@dataclass
class LocalWtctl:
    world: World
    remote_files: Mapping[str, str | bytes] = field(default_factory=lambda: {"a.txt": "one\n"})
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    clean_paths: dict[str, Path] = field(default_factory=dict)
    removed_ids: list[str] = field(default_factory=list)
    sources: dict[str, Path] = field(default_factory=dict)  # throwaway id -> its root
    create_exit: int = 0
    remove_exit: int = 0
    reused: bool = False
    source_label: str = "remote"
    extra_labels: Sequence[str] = ()
    before_extract: Any = None  # a callable run just before the extract validates anything
    remote_after: Any = None  # a callable(path) run after the commit
    remote_setup: Any = None  # a callable(path) run on the fresh checkout before its commit
    _n: int = 0

    # -- create ------------------------------------------------------------------------------

    def create_throwaway(
        self,
        *,
        repo: str,
        ref: str,
        labels: Sequence[tuple[str, str]],
        source: str | None = None,
        actor: str | None = None,
    ) -> Result:
        self.calls.append(
            ("create", {"repo": repo, "ref": ref, "labels": list(labels), "source": source})
        )
        if self.create_exit:
            return _error("create_failed", self.create_exit, "boom")
        self._n += 1
        wt = _clean_id(self._n)
        path = self.world.root / "tw" / f"clean{self._n}"
        path.mkdir(parents=True)
        path.chmod(0o700)
        plain_git(self.world, ["init", "-q", "-b", "main", "."], cwd=path)
        for rel, data in self.remote_files.items():
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, bytes):
                target.write_bytes(data)
            else:
                target.write_text(data)
        if self.remote_setup is not None:
            self.remote_setup(path)
        plain_git(self.world, ["add", "-A", "-f"], cwd=path)
        plain_git(self.world, ["commit", "-q", "-m", "base", "--allow-empty"], cwd=path)
        if self.remote_after is not None:
            self.remote_after(path)
        self.clean_paths[wt] = path
        record = wt_record(
            wt, None, base_dir=str(path.parent), path=str(path), ref=ref, source=self.source_label,
            labels=sorted([f"{k}={v}" for k, v in labels] + list(self.extra_labels)),
        )  # fmt: skip
        doc = {
            "record": record, "branch_action": None, "bootstrap": None, "reused": self.reused,
            "warnings": [], "dry_run": False,
        }  # fmt: skip
        schemas.validate("wtctl/cli/create.json", doc)
        return _result(doc)

    # -- remove ------------------------------------------------------------------------------

    def remove(self, selector: str, *, actor: str | None = None, timeout: Any = None) -> Result:
        self.calls.append(("remove", {"selector": selector}))
        if self.remove_exit:
            return _error("internal", self.remove_exit, "cannot remove")
        path = self.clean_paths.get(selector)
        if path is None:
            return _error("not_found", 10, "no such record")
        shutil.rmtree(path)
        del self.clean_paths[selector]
        self.removed_ids.append(selector)
        doc = removed_doc(selector, None)
        schemas.validate("wtctl/cli/remove.json", doc)
        return _result(doc)

    # -- extract -----------------------------------------------------------------------------

    def extract(
        self,
        selector: str,
        *,
        dest: str | os.PathLike[str],
        files_from: str | os.PathLike[str] | None = None,
        delete_from: str | os.PathLike[str] | None = None,
        actor: str | None = None,
    ) -> Result:
        self.calls.append(
            ("extract", {"selector": selector, "dest": os.fspath(dest),
                         "files_from": files_from, "delete_from": delete_from})
        )  # fmt: skip
        if self.before_extract is not None:
            self.before_extract()
        source = self.sources.get(selector)
        dest_path = Path(dest)
        if source is None:
            return _error("not_found", 10, "no such record")
        if dest_path not in self.clean_paths.values():
            return _error("usage", 2, "unknown destination")
        copy = _split(Path(files_from).read_bytes()) if files_from else []
        delete = _split(Path(delete_from).read_bytes()) if delete_from else []
        entries = [(rel, True) for rel in copy] + [(rel, False) for rel in delete]
        problems: dict[int, str] = {}  # one error per entry: the first problem found
        for i, (rel, _) in enumerate(entries):
            if _git_component(rel):
                problems[i] = "git_component"
            elif path_problem(rel) is not None:
                problems[i] = "invalid_path"
        keys = [_folded(rel) for rel, _ in entries]
        for i, key in enumerate(keys):
            for j in range(i):
                if keys[j] == key:
                    problems.setdefault(i, "duplicate")  # the later one of an equal pair
                elif key.startswith(keys[j] + "/") or keys[j].startswith(key + "/"):
                    problems.setdefault(i, "duplicate")  # both members of a prefix pair
                    problems.setdefault(j, "duplicate")
        payload: dict[str, bytes] = {}
        for i, (rel, is_copy) in enumerate(entries):
            if i in problems:
                continue
            err = self._source_problem(source, rel) if is_copy else None
            err = err or self._dest_problem(dest_path, rel)
            if err is not None:
                problems[i] = err
            elif is_copy:
                payload[rel] = (source / rel).read_bytes()
        errors = [{"path": entries[i][0], "error": code} for i, code in sorted(problems.items())]
        if errors:
            return _error("extract_invalid", 12, f"{len(errors)} paths refused",
                          details={"paths": errors})  # fmt: skip
        written: list[dict[str, Any]] = []
        for rel, data in payload.items():
            target = dest_path / rel
            created = not target.exists()
            mode = 0o644 if created else stat.S_IMODE(target.stat().st_mode) & 0o777
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.parent / ".wtctl-extract-tmp"
            tmp.write_bytes(data)
            tmp.chmod(mode)
            os.replace(tmp, target)
            written.append(
                {"path": rel, "bytes": len(data), "mode": f"{mode:04o}", "created": created}
            )
        deleted: list[dict[str, str]] = []
        for rel in delete:
            target = dest_path / rel
            if target.exists() or target.is_symlink():
                target.unlink()
                deleted.append({"path": rel, "result": "deleted"})
            else:
                deleted.append({"path": rel, "result": "absent"})
        doc = {
            "record_id": selector, "dest": str(dest_path), "written": written, "deleted": deleted,
            "dry_run": False,
        }  # fmt: skip
        schemas.validate("wtctl/cli/extract.json", doc)
        return _result(doc)

    @staticmethod
    def _source_problem(root: Path, rel: str) -> str | None:
        cur = root
        parts = rel.split("/")
        for i, part in enumerate(parts):
            cur = cur / part
            try:
                info = os.lstat(cur)
            except OSError:
                return "not_found"
            if stat.S_ISLNK(info.st_mode):
                return "symlink"
            if i < len(parts) - 1:
                if not stat.S_ISDIR(info.st_mode):
                    return "not_found"
                continue
            if not stat.S_ISREG(info.st_mode):
                return "not_regular"
            if info.st_nlink != 1:
                return "hard_link"
            if info.st_size > MAX_FILE_BYTES:
                return "too_large"
        return None

    @staticmethod
    def _dest_problem(dest: Path, rel: str) -> str | None:
        cur = dest
        parts = rel.split("/")
        for i, part in enumerate(parts):
            cur = cur / part
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(info.st_mode):
                return "dest_conflict"
            if i < len(parts) - 1:
                if not stat.S_ISDIR(info.st_mode):
                    return "dest_conflict"
            elif not stat.S_ISREG(info.st_mode):
                return "dest_conflict"
        return None
