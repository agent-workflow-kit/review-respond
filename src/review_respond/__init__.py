"""review-respond: Respond to review comments on your own pull requests, with fixes and replies
you confirm."""

from importlib import metadata

try:
    __version__ = metadata.version("review-respond")
except metadata.PackageNotFoundError:
    # Running from a source tree that was never installed: say so rather than invent a number.
    __version__ = "0.0.0+unknown"
