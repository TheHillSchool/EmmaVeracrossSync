"""Logging for an unattended daily job.

Two things matter here beyond the usual setup:

1. Secret redaction. This app handles student, parent, and employee records
   across two platforms. A stack trace or a debug dump of a request can easily
   carry an API key or a bearer token into a log file that outlives the run, so
   every record passes through a filter that scrubs known secrets first.

2. Windows compatibility. Log files are opened as UTF-8 explicitly, because the
   Windows default (cp1252) raises UnicodeEncodeError on names with accented
   characters -- which a school directory certainly contains.
"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

REDACTED = "***REDACTED***"

# Catches secrets that arrive in shapes we did not register, e.g. a bearer token
# minted at runtime or an Authorization header echoed back in an error body.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/=]{8,}", re.I), r"\1" + REDACTED),
    (re.compile(r"(Basic\s+)[A-Za-z0-9+/=]{8,}", re.I), r"\1" + REDACTED),
    (
        re.compile(
            r"([\"']?(?:access_token|client_secret|private_key|password|api_key)"
            r"[\"']?\s*[:=]\s*[\"']?)[^\s\"',}&]+",
            re.I,
        ),
        r"\1" + REDACTED,
    ),
)


class RedactingFilter(logging.Filter):
    """Scrubs configured secret literals and token-shaped strings from records.

    Applied to the formatted message and to any `args`, so both
    `log.info("key=%s", secret)` and `log.info(f"key={secret}")` are covered.
    """

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        # Longest first, so a secret that contains another is masked whole.
        self._secrets = sorted(
            {s for s in secrets if s and len(s) >= 6}, key=len, reverse=True
        )

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, REDACTED)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._scrub(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._scrub(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            else:
                record.args = tuple(
                    self._scrub(a) if isinstance(a, str) else a for a in record.args
                )
        return True


def setup_logging(
    level: str = "INFO",
    log_dir: Path | None = None,
    secrets: tuple[str, ...] = (),
    console: bool = True,
) -> logging.Logger:
    """Configure root logging and return the app logger.

    Args:
        level: Level name for this app's output.
        log_dir: Directory for the rotating log file. Skipped if None or if the
            directory cannot be created -- console output still works, so a
            permissions problem on the server degrades instead of crashing.
        secrets: Literal secret values to scrub from all output.
        console: Whether to also log to stderr.
    """
    redactor = RedactingFilter(secrets)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)-22s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setLevel(getattr(logging, level, logging.INFO))
        stream.setFormatter(formatter)
        stream.addFilter(redactor)
        root.addHandler(stream)

    if log_dir is not None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_dir / "sync.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=10,
                encoding="utf-8",
            )
            # The file always keeps DEBUG: for a job that runs unattended at
            # 2am, the log is the only record of what happened.
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            root.addHandler(file_handler)
        except OSError as exc:
            logging.getLogger(__name__).warning(
                "File logging disabled, could not use %s: %s", log_dir, exc
            )

    # urllib3 logs full URLs at DEBUG; keep it quiet so query strings that may
    # carry identifiers stay out of the log.
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return logging.getLogger("sync")
