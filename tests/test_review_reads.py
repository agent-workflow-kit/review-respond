"""The forgectl `reviews` read: the fake, the gateway wrapper and the strict answer check
(docs/interface.md: Review bodies: detection; design D-34, D-36)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from review_respond.detect import ReadReview, ReviewRead, read_pr_reviews
from review_respond.errors import CliError
from review_respond.gateway import Gateway
from tests.harness import builders
from tests.harness.builders import PR
from tests.harness.fakes import Fakes


def answer(fakes: Fakes, doc: dict[str, Any], **kwargs: Any) -> None:
    """Script a `reviews` answer without the schema check (a hostile or newer forgectl)."""
    fakes.script("forgectl", "reviews", json=doc, schema=False, **kwargs)


def latest_item() -> dict[str, Any]:
    return {
        "login": "reviewer-one",
        "id": "acct-1",
        "state": "approved",
        "commit_sha": builders.HEAD_A,
        "at": builders.TS,
        "can_push": True,
    }


def good() -> dict[str, Any]:
    doc = builders.forgectl_reviews(
        [
            builders.review("gh:r:PRR_a", "please fix", state="changes_requested"),
            builders.review("gh:r:PRR_b", "", state="approved", commit_sha=None),
            builders.review("gh:r:PRR_c", "hidden", minimized=True),
        ]
    )
    doc["latest_by_reviewer"] = [latest_item()]
    return doc


def test_the_fake_answers_a_valid_reviews_document(gateway: Gateway, fakes: Fakes) -> None:
    fakes.script("forgectl", "reviews", json=good())
    result = gateway.forgectl.reviews(PR)
    assert result.returncode == 0
    assert [r["minimized"] for r in result.json["reviews"]] == [False, False, True]


def test_the_fake_refuses_to_script_a_review_without_minimized(fakes: Fakes) -> None:
    from jsonschema import ValidationError

    doc = good()
    del doc["reviews"][0]["minimized"]
    with pytest.raises(ValidationError):
        fakes.script("forgectl", "reviews", json=doc)


def test_the_fake_refuses_to_script_an_extra_review_member(fakes: Fakes) -> None:
    from jsonschema import ValidationError

    doc = good()
    doc["reviews"][0]["updated_at"] = builders.TS
    with pytest.raises(ValidationError):
        fakes.script("forgectl", "reviews", json=doc)


def test_read_pr_reviews_parses_every_member(gateway: Gateway, fakes: Fakes) -> None:
    answer(fakes, good())
    read = read_pr_reviews(gateway, PR)
    assert isinstance(read, ReviewRead)
    assert read.complete is True and read.pr == PR
    first, second, third = read.reviews
    assert isinstance(first, ReadReview)
    assert (first.id, first.state, first.body, first.minimized) == (
        "gh:r:PRR_a",
        "changes_requested",
        "please fix",
        False,
    )
    assert first.commit_sha == builders.HEAD_A and first.author_login == "reviewer-one"
    assert second.commit_sha is None and second.body == ""
    assert third.minimized is True


def test_an_incomplete_read_is_returned_as_it_is(gateway: Gateway, fakes: Fakes) -> None:
    answer(fakes, builders.forgectl_reviews([], complete=False))
    read = read_pr_reviews(gateway, PR)
    assert read.complete is False and read.reviews == ()


def test_a_pr_with_no_reviews_is_an_empty_complete_read(gateway: Gateway, fakes: Fakes) -> None:
    answer(fakes, builders.forgectl_reviews([]))
    assert read_pr_reviews(gateway, PR).reviews == ()


def drop(*path: str) -> Any:
    def mutate(doc: dict[str, Any]) -> None:
        target: Any = doc
        for step in path[:-1]:
            target = target[int(step)] if step.isdigit() else target[step]
        del target[path[-1]]

    return mutate


def add(*path: str) -> Any:
    def mutate(doc: dict[str, Any]) -> None:
        target: Any = doc
        for step in path:
            target = target[int(step)] if step.isdigit() else target[step]
        target["extra"] = 1

    return mutate


def setv(path: tuple[str, ...], value: Any) -> Any:
    def mutate(doc: dict[str, Any]) -> None:
        target: Any = doc
        for step in path[:-1]:
            target = target[int(step)] if step.isdigit() else target[step]
        target[int(path[-1]) if path[-1].isdigit() else path[-1]] = value

    return mutate


BAD_ANSWERS = {
    "review lacks minimized": drop("reviews", "0", "minimized"),
    "review lacks body": drop("reviews", "0", "body"),
    "review lacks submitted_at": drop("reviews", "0", "submitted_at"),
    "review has an extra member": add("reviews", "0"),
    "review has updated_at": setv(("reviews", "0", "updated_at"), builders.TS),
    "top level lacks reviews": drop("reviews"),
    "top level lacks complete": drop("complete"),
    "top level lacks head_sha": drop("head_sha"),
    "top level has an extra member": add(),
    "minimized is a string": setv(("reviews", "0", "minimized"), "false"),
    "minimized is null": setv(("reviews", "0", "minimized"), None),
    "minimized is an int": setv(("reviews", "0", "minimized"), 0),
    "complete is a string": setv(("complete",), "true"),
    "unknown state": setv(("reviews", "0", "state"), "pending"),
    "state is null": setv(("reviews", "0", "state"), None),
    "id of a comment": setv(("reviews", "0", "id"), "gh:ic:PRR_a"),
    "id is a number": setv(("reviews", "0", "id"), 5),
    "body is null": setv(("reviews", "0", "body"), None),
    "body is a lone surrogate": setv(("reviews", "0", "body"), "a\udcffb"),
    "submitted_at is not a time": setv(("reviews", "0", "submitted_at"), "yesterday"),
    "commit_sha is short": setv(("reviews", "0", "commit_sha"), "abc"),
    "author lacks is_bot": drop("reviews", "0", "author", "is_bot"),
    "author has an extra member": add("reviews", "0", "author"),
    "reviews is an object": setv(("reviews",), {}),
    "a review is a string": setv(("reviews", "0"), "x"),
    "another PR": setv(("pr",), "git.example.test/org/repo#8"),
    "head_sha is not a sha": setv(("head_sha",), "HEAD"),
    "duplicate review id": setv(("reviews", "1", "id"), "gh:r:PRR_a"),
    "latest_by_reviewer is an object": setv(("latest_by_reviewer",), {}),
    "review_decision is unknown": setv(("review_decision",), "maybe"),
    "approvals is negative": setv(("approvals",), -1),
    "approvals_at_head is a string": setv(("approvals_at_head",), "x"),
    "latest item lacks can_push": drop("latest_by_reviewer", "0", "can_push"),
    "latest item has an extra member": add("latest_by_reviewer", "0"),
    "latest item is a string": setv(("latest_by_reviewer", "0"), "x"),
    "latest item state is commented": setv(("latest_by_reviewer", "0", "state"), "commented"),
    "latest item login is empty": setv(("latest_by_reviewer", "0", "login"), ""),
    "latest item id is a number": setv(("latest_by_reviewer", "0", "id"), 5),
    "latest item commit_sha is short": setv(("latest_by_reviewer", "0", "commit_sha"), "abc"),
    "latest item at is not a time": setv(("latest_by_reviewer", "0", "at"), "yesterday"),
    "latest item can_push is a string": setv(("latest_by_reviewer", "0", "can_push"), "yes"),
}


@pytest.mark.parametrize("name", sorted(BAD_ANSWERS))
def test_a_malformed_answer_is_bad_output(gateway: Gateway, fakes: Fakes, name: str) -> None:
    doc = copy.deepcopy(good())
    BAD_ANSWERS[name](doc)
    answer(fakes, doc)
    with pytest.raises(CliError) as caught:
        read_pr_reviews(gateway, PR)
    assert caught.value.code == "lower_failed"
    assert caught.value.lower == {  # type: ignore[attr-defined]
        "code": "bad_output",
        "message": "forgectl reviews output does not fit",
    }


def test_a_non_object_answer_is_bad_output(gateway: Gateway, fakes: Fakes) -> None:
    fakes.script("forgectl", "reviews", stdout="[]\n", schema=False)
    with pytest.raises(CliError) as caught:
        read_pr_reviews(gateway, PR)
    assert caught.value.lower["code"] == "bad_output"  # type: ignore[attr-defined]


def test_a_forgectl_error_envelope_is_its_own_code(gateway: Gateway, fakes: Fakes) -> None:
    fakes.script(
        "forgectl",
        "reviews",
        exit=10,
        json=builders.error_envelope("not_found", "no such PR"),
    )
    with pytest.raises(CliError) as caught:
        read_pr_reviews(gateway, PR)
    assert caught.value.code == "lower_failed"
    assert caught.value.lower["code"] == "not_found"  # type: ignore[attr-defined]


def test_the_read_makes_one_reviews_call_and_no_comments_call(
    gateway: Gateway, fakes: Fakes
) -> None:
    answer(fakes, good())
    read_pr_reviews(gateway, PR)
    assert [(c.tool, c.argv) for c in fakes.calls()] == [("forgectl", ["reviews", PR, "--json"])]


def test_a_latest_item_with_null_members_is_accepted(gateway: Gateway, fakes: Fakes) -> None:
    doc = good()
    doc["latest_by_reviewer"] = [
        {**latest_item(), "id": None, "commit_sha": None, "at": None, "can_push": None}
    ]
    answer(fakes, doc)
    assert read_pr_reviews(gateway, PR).complete is True


def test_a_large_reviews_answer_is_read_under_the_comments_cap(
    gateway: Gateway, fakes: Fakes
) -> None:
    body = "x" * 60_000  # 150 of them are about 9 MB, past the 8 MiB cap of the small reads
    doc = builders.forgectl_reviews([builders.review(f"gh:r:PRR_{i}", body) for i in range(150)])
    answer(fakes, doc)
    assert len(read_pr_reviews(gateway, PR).reviews) == 150
