"""The chat keeps its history, and stays responsive, whatever the tokenizer host does.

tiktoken runs unmodified here: only the URL and the size of the encoding are fake.
"""

import asyncio
import base64
import hashlib
import logging
import os
import runpy
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import tiktoken
from tiktoken.load import load_tiktoken_bpe

from backend.app import token_counter
from backend.app.auth import verify_api_key
from backend.app.request_deadline import RequestDeadline
from backend.app.session import session_manager
from backend.main import app
from backend.tests.conftest import make_llm_response

LLM_CALL = "backend.main.llm_client.get_llm_response_with_tools"
SECRET = "Mi correo es cliente@example.com"
STALL_SECONDS = 3.0


@pytest.fixture
def tokenizer_url() -> Iterator[str]:
    """URL of a host that accepts connections and then stays silent."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        accepted: list[socket.socket] = []

        def hang_up() -> None:
            try:
                server.settimeout(0.01)
                while True:
                    accepted.append(server.accept()[0])
            except OSError:
                server.close()  # Refuse the connections that come later.
            for connection in accepted:
                connection.close()

        # Ends the stall so that code without a time limit fails, not hangs.
        timer = threading.Timer(STALL_SECONDS, hang_up)
        timer.start()
        yield f"http://127.0.0.1:{server.getsockname()[1]}/fake.tiktoken"
        timer.cancel()
        hang_up()
        # The next test must not join this test's failed load.
        give_up_at = time.monotonic() + 5
        while token_counter._loads and time.monotonic() < give_up_at:
            time.sleep(0.01)


@pytest.fixture
def encoding_file(
    tokenizer_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Serve ``o200k_base`` from ``tokenizer_url`` with an empty temp cache.

    Returns:
        A directory holding the encoding as the build bundles it.
    """
    content = b"".join(
        base64.b64encode(bytes([byte])) + b" %d\n" % byte for byte in range(256)
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    cache_name = hashlib.sha1(tokenizer_url.encode()).hexdigest()
    (bundle / cache_name).write_bytes(content)

    def constructor() -> dict[str, Any]:
        return {
            "name": "o200k_base",
            "pat_str": r"(?s).",
            "mergeable_ranks": load_tiktoken_bpe(
                tokenizer_url, hashlib.sha256(content).hexdigest()
            ),
            "special_tokens": {},
        }

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(empty))
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    monkeypatch.setattr(
        tiktoken.registry, "ENCODING_CONSTRUCTORS", {"o200k_base": constructor}
    )
    for name in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        # Setting it first makes monkeypatch undo what the app sets later.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setitem(app.dependency_overrides, verify_api_key, lambda: "key")
    return bundle


async def _chat(client: httpx.AsyncClient, **body: str) -> dict[str, Any]:
    response = await client.post("/chat", json=body, timeout=30)
    assert response.status_code == 200
    return response.json()


def _client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.asyncio
async def test_history_is_kept_offline_with_the_bundled_encoding(
    encoding_file: Path,
) -> None:
    token_counter.use_bundled_encodings(encoding_file)
    answer = make_llm_response(text="[INTENT: FAQ] Anotado")

    with patch(LLM_CALL, return_value=answer) as llm:
        async with _client() as client:
            started = time.monotonic()
            first = await _chat(client, message=SECRET)
            await _chat(client, message="Y ahora?", session_id=first["session_id"])

    assert time.monotonic() - started < STALL_SECONDS
    assert SECRET in llm.call_args.kwargs["context"]


@pytest.mark.asyncio
async def test_stalled_download_blocks_neither_health_nor_the_answer(
    encoding_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(token_counter, "MAX_LOAD_SECONDS", 0.5, raising=False)
    caplog.set_level(logging.WARNING)
    answer = make_llm_response(text="[INTENT: FAQ] Hola")

    with patch(LLM_CALL, return_value=answer) as llm:
        async with _client() as client:
            started = time.monotonic()
            chat = asyncio.create_task(_chat(client, message=SECRET))
            await asyncio.sleep(0.1)
            assert (await client.get("/health")).status_code == 200
            health_seconds = time.monotonic() - started
            body = await chat
            chat_seconds = time.monotonic() - started
            started = time.monotonic()
            await _chat(client, message="Sigo?", session_id=body["session_id"])
            next_seconds = time.monotonic() - started

    assert health_seconds < 0.4
    assert chat_seconds < 1.5
    assert next_seconds < 0.4, "later requests must not wait for the same stall"
    # Fail-closed (#262): no history without a token count, and it is logged.
    assert llm.call_args.kwargs["context"] == ""
    dropped = [r.getMessage() for r in caplog.records if "history dropped" in r.message]
    assert len(dropped) == 2 and "dropped_turns=1" in dropped[1]
    assert "TimeoutError" in dropped[0] and "cliente" not in caplog.text


@pytest.mark.asyncio
async def test_stalled_download_ends_within_the_request_deadline(
    encoding_file: Path,
) -> None:
    deadline = RequestDeadline.from_budget(1.2, 0.2, 0.5, 0.01)

    with (
        patch("backend.main._request_deadline", return_value=deadline),
        patch(LLM_CALL) as llm,
    ):
        async with _client() as client:
            body = await _chat(client, message="Hola")

    assert time.monotonic() < deadline.hard_at
    assert body["intent_type"] == "request_timeout"
    llm.assert_not_called()


@pytest.mark.parametrize("operator_directory", [None, "/operator/cache", ""])
def test_import_uses_the_bundle_unless_the_operator_set_a_cache(
    operator_directory: str | None,
    encoding_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = shutil.copy(token_counter.__file__, tmp_path / "token_counter.py")
    bundle = encoding_file.rename(tmp_path / "tiktoken_cache")
    if operator_directory is not None:
        monkeypatch.setenv("TIKTOKEN_CACHE_DIR", operator_directory)

    runpy.run_path(str(module))

    expected = str(bundle) if operator_directory is None else operator_directory
    assert os.environ["TIKTOKEN_CACHE_DIR"] == expected


def test_import_without_a_bundle_keeps_the_default_cache(
    encoding_file: Path, tmp_path: Path
) -> None:
    runpy.run_path(shutil.copy(token_counter.__file__, tmp_path / "token_counter.py"))

    assert "TIKTOKEN_CACHE_DIR" not in os.environ


@pytest.mark.asyncio
async def test_hung_background_work_does_not_delay_history_selection(
    encoding_file: Path,
) -> None:
    """History selection does not queue behind the asyncio default threads."""
    token_counter.use_bundled_encodings(encoding_file)
    release, selected = threading.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    select = session_manager.get_budgeted_context

    def spy(**kwargs: Any) -> Any:
        loop.call_soon_threadsafe(selected.set)
        return select(**kwargs)

    hung = [asyncio.create_task(asyncio.to_thread(release.wait)) for _ in range(40)]
    await asyncio.sleep(0.05)
    answer = make_llm_response(text="[INTENT: FAQ] Hola")
    with (
        patch(LLM_CALL, return_value=answer),
        patch.object(session_manager, "get_budgeted_context", side_effect=spy),
    ):
        async with _client() as client:
            chat = asyncio.create_task(_chat(client, message="Hola"))
            try:
                await asyncio.wait_for(selected.wait(), 2)
            finally:
                release.set()
                await asyncio.gather(*hung)
                await chat
