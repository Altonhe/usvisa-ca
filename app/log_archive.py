"""Persist the watcher's console output in dated files."""

from __future__ import annotations

import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Iterator, TextIO


class _DailyArchive:
    def __init__(self, directory: Path, retention_days: int, errors: TextIO) -> None:
        self.directory = directory
        self.retention_days = retention_days
        self.errors = errors
        self.day: date | None = None
        self.file: TextIO | None = None
        self.lock = RLock()
        self.reported_error = False

    def _report_error(self, exc: OSError) -> None:
        if not self.reported_error:
            print(f"log archive error at {self.directory}: {exc}", file=self.errors, flush=True)
            self.reported_error = True

    def _rotate(self) -> None:
        today = date.today()
        if today == self.day:
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._close()
        self.file = (self.directory / f"watcher-{today}.log").open(
            "a", encoding="utf-8", errors="backslashreplace", buffering=1,
        )
        self.day = today
        cutoff = today.toordinal() - self.retention_days
        for path in self.directory.glob("watcher-????-??-??.log"):
            try:
                file_day = date.fromisoformat(path.stem.removeprefix("watcher-"))
            except ValueError:
                continue
            if file_day.toordinal() <= cutoff:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    self._report_error(exc)

    def refresh(self) -> None:
        with self.lock:
            try:
                self._rotate()
            except OSError as exc:
                self._report_error(exc)

    def write(self, text: str) -> None:
        with self.lock:
            try:
                self._rotate()
                assert self.file is not None
                self.file.write(text)
            except OSError as exc:
                self._report_error(exc)

    def flush(self) -> None:
        with self.lock:
            if self.file is not None:
                try:
                    self.file.flush()
                except OSError as exc:
                    self._report_error(exc)

    def _close(self) -> None:
        if self.file is not None:
            try:
                self.file.close()
            except OSError as exc:
                self._report_error(exc)
            finally:
                self.file = None
                self.day = None

    def close(self) -> None:
        with self.lock:
            self._close()


class _Tee:
    def __init__(self, stream: TextIO, archive: _DailyArchive) -> None:
        self.stream = stream
        self.archive = archive

    def write(self, text: str) -> int:
        with self.archive.lock:
            written = self.stream.write(text)
            self.archive.write(text)
        return written

    def flush(self) -> None:
        with self.archive.lock:
            self.stream.flush()
            self.archive.flush()

    def __getattr__(self, name: str):
        return getattr(self.stream, name)


@contextmanager
def archive_console(directory: Path, retention_days: int) -> Iterator[None]:
    stdout, stderr = sys.stdout, sys.stderr
    archive = _DailyArchive(directory, retention_days, stderr)
    archive.refresh()
    stop = Event()

    def maintain() -> None:
        while not stop.wait(60):
            archive.refresh()

    cleanup = Thread(target=maintain, name="log-archive", daemon=True)
    cleanup.start()
    try:
        with redirect_stdout(_Tee(stdout, archive)), redirect_stderr(_Tee(stderr, archive)):
            yield
    finally:
        stop.set()
        cleanup.join()
        archive.close()
