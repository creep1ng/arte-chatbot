"""Typed token counting primitives backed by local tiktoken encodings."""

import os
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Final, Protocol

import tiktoken

# Filled at build time by scripts/bundle_tokenizer.py; absent in a checkout.
BUNDLED_CACHE_DIR: Final[Path] = Path(__file__).with_name("tiktoken_cache")
MAX_LOAD_SECONDS: Final[float] = 5.0

TOKEN_COUNTER_LOAD_ERRORS: tuple[type[Exception], ...] = (
    KeyError,
    OSError,
    RuntimeError,
    ValueError,
)


def use_bundled_encodings(directory: Path = BUNDLED_CACHE_DIR) -> None:
    """Point tiktoken at the shipped encodings unless a cache is configured.

    Args:
        directory: Directory with the shipped encoding files.
    """
    configured = {"TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"} & os.environ.keys()
    if directory.is_dir() and not configured:
        os.environ["TIKTOKEN_CACHE_DIR"] = str(directory)


use_bundled_encodings()

_loads: dict[str, tuple[Future[tiktoken.Encoding], float]] = {}
_loads_lock = threading.Lock()


def _load_encoding(name: str, timeout_seconds: float) -> tiktoken.Encoding:
    """Load an encoding, giving up on a stalled download.

    Without the shipped file tiktoken downloads it with no timeout, so the load
    runs in a daemon thread that callers can stop waiting for. Callers share a
    load in progress, and one that already ran for ``MAX_LOAD_SECONDS`` fails
    at once instead of delaying every request.

    Args:
        name: The tiktoken encoding name.
        timeout_seconds: Longest time this caller can wait.

    Returns:
        The loaded encoding.

    Raises:
        TimeoutError: If the encoding is not ready in time.
    """

    def run(load: Future[tiktoken.Encoding]) -> None:
        try:
            load.set_result(tiktoken.get_encoding(name))
        except BaseException as error:
            load.set_exception(error)
        finally:
            with _loads_lock:
                del _loads[name]

    with _loads_lock:
        load, give_up_at = _loads.get(name, (None, 0.0))
        if load is None:
            load, give_up_at = Future(), time.monotonic() + MAX_LOAD_SECONDS
            _loads[name] = (load, give_up_at)
            threading.Thread(target=run, args=(load,), daemon=True).start()
    remaining = min(timeout_seconds, give_up_at - time.monotonic())
    return load.result(timeout=max(0.0, remaining))


class TokenCounter(Protocol):
    """Contract for deterministic text token counting."""

    def count(self, text: str) -> int:
        """Count encoded tokens in ``text``."""
        ...


class TiktokenTokenCounter:
    """Token counter backed by a named tiktoken encoding."""

    def __init__(
        self, encoding_name: str, load_timeout_seconds: float = MAX_LOAD_SECONDS
    ) -> None:
        self._encoding = _load_encoding(encoding_name, load_timeout_seconds)

    def count(self, text: str) -> int:
        """Return the deterministic number of encoded tokens in ``text``."""
        return len(self._encoding.encode(text))
