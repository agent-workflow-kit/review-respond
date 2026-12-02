"""The offline helpers of the live tests."""

from __future__ import annotations

import pytest

from tests.harness.livecreds import credential_env, version_tuple


def test_credential_env_keeps_only_the_allowlist() -> None:
    environ = {
        "GH_TOKEN": "a",
        "GITLAB_TOKEN": "b",
        "FORGECTL_HOME": "c",
        "PR_COMMENT_X": "d",
        "HOME": "/root",
        "ANTHROPIC_API_KEY": "k",
        "GITHUB_TOKEN": "",
    }
    assert credential_env(environ) == {
        "GH_TOKEN": "a",
        "GITLAB_TOKEN": "b",
        "FORGECTL_HOME": "c",
        "PR_COMMENT_X": "d",
    }


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("forgectl 0.57.0\n", (0, 57, 0)),
        ("forgectl 0.57.0-dev", (0, 57, 0)),
        ("forgectl v0.58.1+abc", (0, 58, 1)),
    ],
)
def test_version_tuple_reads_the_leading_numbers(text: str, want: tuple[int, ...]) -> None:
    assert version_tuple(text) == want


def test_version_tuple_without_a_version_says_so() -> None:
    with pytest.raises(ValueError, match="no version"):
        version_tuple("forgectl")
