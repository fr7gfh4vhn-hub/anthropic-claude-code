"""Error types. Every error a user can cause or fix is a ClipperError with a clear message."""


class ClipperError(Exception):
    """Base error: main.py prints the message and exits with code 1 (no traceback)."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class ConfigError(ClipperError):
    pass


class DownloadError(ClipperError):
    pass


class TranscriptionError(ClipperError):
    pass


class SelectionError(ClipperError):
    pass


class RenderError(ClipperError):
    pass
