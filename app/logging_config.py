from __future__ import annotations

import logging
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _archive_log_file(log_path: Path, backup_count: int) -> None:
    """Rename `log_path` to a timestamped backup and prune oldest backups past `backup_count`."""
    if not log_path.exists() or log_path.stat().st_size == 0:
        return

    stamp = datetime.fromtimestamp(log_path.stat().st_mtime).strftime("%Y-%m-%d_%H-%M-%S")
    candidate = log_path.with_name(f"{log_path.name}.{stamp}")
    counter = 1
    while candidate.exists():
        candidate = log_path.with_name(f"{log_path.name}.{stamp}-{counter}")
        counter += 1
    log_path.rename(candidate)

    if backup_count > 0:
        prefix = f"{log_path.name}."
        backups = sorted(
            (p for p in log_path.parent.iterdir() if p.is_file() and p.name.startswith(prefix)),
            key=lambda p: p.stat().st_mtime,
        )
        for old in backups[: max(0, len(backups) - backup_count)]:
            old.unlink(missing_ok=True)


class RollingLogHandler(TimedRotatingFileHandler):
    """Log4j-style rolling handler: rotates on startup, midnight day change, or size limit."""

    def __init__(
        self,
        filename: Path,
        *,
        max_bytes: int = 5 * 1024 * 1024,
        backup_count: int = 14,
        encoding: str = "utf-8",
    ) -> None:
        self.max_bytes = max_bytes
        super().__init__(
            filename,
            when="midnight",
            interval=1,
            backupCount=backup_count,
            encoding=encoding,
        )

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if super().shouldRollover(record):
            return 1
        if self.max_bytes > 0:
            if self.stream is None:
                self.stream = self._open()
            msg = f"{self.format(record)}\n"
            self.stream.seek(0, 2)
            if self.stream.tell() + len(msg.encode(self.encoding or "utf-8", errors="replace")) >= self.max_bytes:
                return 1
        return 0

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None

        _archive_log_file(Path(self.baseFilename), self.backupCount)

        if not self.delay:
            self.stream = self._open()

        current_time = int(datetime.now().timestamp())
        new_rollover_at = self.computeRollover(current_time)
        while new_rollover_at <= current_time:
            new_rollover_at += self.interval
        self.rolloverAt = new_rollover_at


def configure_file_logging(
    log_file: Path,
    *,
    level: int = logging.INFO,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 14,
    rotate_on_start: bool = True,
) -> Path:
    """Attach a Log4j-style rolling file handler to the root logger (idempotent per path)."""
    resolved = log_file.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)

    for existing in root.handlers:
        if isinstance(existing, RollingLogHandler) and Path(existing.baseFilename).resolve() == resolved:
            return resolved

    if rotate_on_start:
        _archive_log_file(resolved, backup_count)

    handler = RollingLogHandler(
        resolved,
        max_bytes=max_bytes,
        backup_count=backup_count,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root.addHandler(handler)
    return resolved
