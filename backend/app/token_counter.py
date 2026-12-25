"""Typed token counting primitives backed by local tiktoken encodings."""

import os
from pathlib import Path
from typing import Final, Protocol

import tiktoken

# Filled at build time by scripts/bundle_tokenizer.py; absent in a checkout.
BUNDLED_CACHE_DIR: Final[Path] = Path(__file__).with_name("tiktoken_cache")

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


class TokenCounter(Protocol):
    """Contract for deterministic text token counting."""

    def count(self, text: str) -> int:
        """Count encoded tokens in ``text``."""
        ...


class TiktokenTokenCounter:
    """Token counter backed by a named tiktoken encoding."""

    def __init__(self, encoding_name: str) -> None:
        self._encoding = tiktoken.get_encoding(encoding_name)

    def count(self, text: str) -> int:
        """Return the deterministic number of encoded tokens in ``text``."""
        return len(self._encoding.encode(text))
