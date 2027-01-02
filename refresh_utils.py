import logging
import os
import tempfile
import time
import urllib.error
from contextlib import contextmanager
from typing import Callable, Iterator, Optional, Tuple, TypeVar

FETCH_MAX_ATTEMPTS = 2
FETCH_RETRY_DELAYS: Tuple[float, ...] = (15.0,)
NON_RETRYABLE_HTTP_STATUS = {400, 401, 403, 404, 405, 410, 422, 429}
T = TypeVar("T")


def _is_non_retryable(exc: Exception) -> bool:
    """Fail fast on permanent 4xx errors, auth blocks (403), and rate limits (429)."""
    if isinstance(exc, urllib.error.HTTPError) and exc.code in NON_RETRYABLE_HTTP_STATUS:
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int) and status in NON_RETRYABLE_HTTP_STATUS:
        return True
    msg = str(exc)
    return any(f"HTTP {code}" in msg for code in NON_RETRYABLE_HTTP_STATUS)


def retry_call(
    label: str,
    fn: Callable[[], T],
    max_attempts: int = FETCH_MAX_ATTEMPTS,
    retry_delays: Tuple[float, ...] = FETCH_RETRY_DELAYS,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> T:
    """Retry a transient failure at most once with a bounded delay; fail fast on 403/429/4xx."""
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if _is_non_retryable(exc) or attempt >= max_attempts:
                raise
            delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
            logging.warning(
                "%s attempt %d/%d failed (%s); retrying in %.1fs",
                label, attempt, max_attempts, exc, delay,
            )
            sleeper(delay)
    raise RuntimeError(f"{label} failed after {max_attempts} attempts")


@contextmanager
def staged_output(target_path: str) -> Iterator[str]:
    """Yield a same-directory temp path and clean it up unless replaced into target_path."""
    abs_path = os.path.abspath(target_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(abs_path)}.", suffix=".tmp", dir=parent)
    os.close(fd)
    try:
        yield tmp_path
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def atomic_write_text(target_path: str, content: str) -> None:
    """Write UTF-8 text atomically so failures preserve the existing file."""
    with staged_output(target_path) as tmp_path:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp_path, os.path.abspath(target_path))
