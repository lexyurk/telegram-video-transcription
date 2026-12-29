"""Temporary file cleanup."""

import os
from collections.abc import Iterator
from contextlib import contextmanager

from loguru import logger


@contextmanager
def temp_files() -> Iterator[list[str]]:
    """Collect paths and delete them on exit."""
    paths: list[str] = []
    try:
        yield paths
    finally:
        for path in paths:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning(f"Failed to cleanup temp file {path}: {e}")
