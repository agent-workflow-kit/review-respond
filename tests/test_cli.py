import importlib
from importlib import metadata

import pytest

import review_respond
from review_respond.cli import main


def test_version_prints_version_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"review-respond {metadata.version('review-respond')}"


def test_package_version_is_the_installed_distribution_version() -> None:
    assert review_respond.__version__ == metadata.version("review-respond")
    assert review_respond.__version__ != "0.0.0"


def test_version_falls_back_when_the_package_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    try:
        reloaded = importlib.reload(review_respond)
        assert reloaded.__version__ == "0.0.0+unknown"
    finally:
        monkeypatch.undo()
        importlib.reload(review_respond)
    assert review_respond.__version__ == metadata.version("review-respond")


def test_no_args_returns_usage_error() -> None:
    assert main([]) == 2
