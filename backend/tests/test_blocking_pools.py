"""Tests for the separate thread pools behind blocking calls."""

import asyncio
import contextvars
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest

import backend.main as backend_main
from backend.app.blocking_pools import BlockingPool, get_executor, run_blocking
from backend.app.config import settings
from backend.app.conversation_logger import ConversationLogEntry, ConversationLogger
from backend.app.request_deadline import RequestDeadline, RequestDeadlineExceeded
from backend.app.s3_client import S3DownloadError
from backend.tests.conftest import make_llm_response

# More calls than the asyncio default pool can ever hold (32).
MORE_THAN_DEFAULT_POOL = 40


def _deadline(work: float = 5.0, cleanup: float = 1.0) -> RequestDeadline:
    return RequestDeadline.from_budget(work + cleanup + 0.01, 0.01, cleanup, 0.001)


@pytest.fixture
def pool_sizes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Resize the pools for one test and restore the defaults afterwards."""

    def resize(**sizes: int) -> None:
        for name, size in sizes.items():
            monkeypatch.setenv(f"{name.upper()}_MAX_THREADS", str(size))
        settings.reset()
        get_executor.cache_clear()

    resize()
    yield resize
    get_executor.cache_clear()


@pytest.fixture
def hang() -> Iterator[Callable[..., None]]:
    """A dependency that does not answer until the test ends."""
    release = threading.Event()
    yield lambda *args, **kwargs: release.wait(30) and None
    release.set()


async def _settle(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_hanging_datasheets_do_not_delay_chats_or_cleanup(
    pool_sizes: Callable[..., None], hang: Callable[..., None]
) -> None:
    deadline = _deadline()
    hung = [
        asyncio.create_task(backend_main._bounded(deadline, operation, hang))
        for operation in ("s3_download", "file_upload", "file_llm")
        for _ in range(MORE_THAN_DEFAULT_POOL)
    ]
    await asyncio.sleep(0.05)
    delete = MagicMock()
    try:
        async with asyncio.timeout(2):
            chat = await backend_main._bounded(deadline, "llm", lambda: "answer")
            await backend_main._cleanup_file(
                MagicMock(delete_file=delete), "file-1", deadline, "request-1"
            )
    finally:
        await _settle(hung)
    assert chat == "answer"
    delete.assert_called_once()


@pytest.mark.asyncio
async def test_hanging_chats_do_not_block_cleanup(
    pool_sizes: Callable[..., None], hang: Callable[..., None]
) -> None:
    deadline = _deadline()
    hung = [
        asyncio.create_task(backend_main._bounded(deadline, "llm", hang))
        for _ in range(2 * settings.chat_max_threads)
    ]
    await asyncio.sleep(0.05)
    delete = MagicMock()
    try:
        await backend_main._cleanup_file(
            MagicMock(delete_file=delete), "file-1", deadline, "request-1"
        )
    finally:
        await _settle(hung)
    delete.assert_called_once()


@pytest.mark.asyncio
async def test_hanging_conversation_logs_take_no_request_threads(
    pool_sizes: Callable[..., None],
) -> None:
    pool_sizes(chat=4, datasheet=4)
    release = threading.Event()
    entry = ConversationLogEntry(
        session_id="s1",
        turn_number=1,
        timestamp="2026-05-07T20:39:00Z",
        user_message="hola",
        bot_response="hola",
        intent_type="FAQ",
        escalate=False,
        input_tokens=0,
        output_tokens=0,
        total_tokens=0,
        response_time_ms=1.0,
        model="m",
        git_commit_hash="",
    )
    log = ConversationLogger(
        MagicMock(put_object=lambda **_: release.wait(30)), bucket="b"
    )
    logs = [
        asyncio.create_task(log.log_turn(entry)) for _ in range(MORE_THAN_DEFAULT_POOL)
    ]
    await asyncio.sleep(0.05)
    try:
        async with asyncio.timeout(2):
            for operation in ("llm", "catalog", "s3_download"):
                await backend_main._bounded(_deadline(), operation, lambda: None)
    finally:
        release.set()  # The event loop joins the default pool when it closes.
        await _settle(logs)


@pytest.mark.asyncio
async def test_context_variables_reach_the_threads(
    pool_sizes: Callable[..., None],
) -> None:
    variable: contextvars.ContextVar[str] = contextvars.ContextVar("v", default="")
    variable.set("request-1")
    seen: list[str] = []
    for operation in ("llm", "file_llm"):
        seen.append(await backend_main._bounded(_deadline(), operation, variable.get))
    client = MagicMock(delete_file=lambda *a, **k: seen.append(variable.get()))
    await backend_main._cleanup_file(client, "file-1", _deadline(), "request-1")
    assert seen == ["request-1"] * 3


@pytest.mark.asyncio
async def test_deadline_includes_the_wait_for_a_thread(
    pool_sizes: Callable[..., None], hang: Callable[..., None]
) -> None:
    pool_sizes(datasheet=1)
    hung = asyncio.create_task(run_blocking(BlockingPool.DATASHEET, hang))
    await asyncio.sleep(0.02)
    never = MagicMock()
    deadline = _deadline(work=0.1, cleanup=0.5)
    with pytest.raises(RequestDeadlineExceeded) as raised:
        await backend_main._bounded(deadline, "file_llm", never)
    assert raised.value.timeout_class == "operation_timeout"
    assert deadline.remaining_cleanup_seconds() > 0.3  # the reserve is untouched
    await _settle([hung])
    never.assert_not_called()


@pytest.mark.asyncio
async def test_client_timeout_excludes_the_wait_for_a_thread(
    pool_sizes: Callable[..., None],
) -> None:
    pool_sizes(datasheet=1)
    first = asyncio.create_task(
        run_blocking(BlockingPool.DATASHEET, lambda: time.sleep(0.3))
    )
    await asyncio.sleep(0.02)
    timeout = await backend_main._bounded(
        _deadline(work=1.0),
        "s3_download",
        lambda *, timeout_seconds: timeout_seconds,
        pass_timeout=True,
    )
    await first
    assert 0 < timeout < 0.8


@pytest.mark.asyncio
async def test_cancelling_drops_queued_calls_and_lets_started_ones_finish(
    pool_sizes: Callable[..., None],
) -> None:
    pool_sizes(chat=1)
    release, finished = threading.Event(), threading.Event()

    def started() -> None:
        release.wait(5)
        finished.set()

    queued = MagicMock()
    tasks = [
        asyncio.create_task(backend_main._bounded(_deadline(), "llm", function))
        for function in (started, queued)
    ]
    await asyncio.sleep(0.05)
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [type(result) for result in results] == [asyncio.CancelledError] * 2
    release.set()
    assert await run_blocking(BlockingPool.CHAT, finished.is_set)
    queued.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_datasheet_request_still_deletes_its_file(
    pool_sizes: Callable[..., None], hang: Callable[..., None]
) -> None:
    pool_sizes(datasheet=1)
    answering = threading.Event()

    def answer(**_: object) -> None:
        answering.set()
        hang()

    files = MagicMock()
    files.upload_pdf.return_value = "file-1"
    s3 = MagicMock()
    s3.download_pdf.return_value = b"%PDF-1.4"
    arguments = '{"ruta_s3": "raw/paneles/p0.pdf"}'
    with patch("backend.main.get_catalog"):
        request = asyncio.create_task(
            backend_main._process_leer_ficha_tecnica(
                {"function": {"name": "leer_ficha_tecnica", "arguments": arguments}},
                "datos",
                "session-1",
                MagicMock(get_llm_response_with_file=answer),
                s3,
                files,
                deadline=_deadline(),
            )
        )
        while not answering.is_set():
            await asyncio.sleep(0.01)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    assert files.delete_file.call_args.args == ("file-1",)


@pytest.mark.parametrize("operation", ["llm", "s3_download"])
@pytest.mark.asyncio
async def test_errors_keep_their_type(
    pool_sizes: Callable[..., None], operation: str
) -> None:
    error = S3DownloadError("missing")
    with pytest.raises(S3DownloadError) as raised:
        await backend_main._bounded(
            _deadline(), operation, MagicMock(side_effect=error)
        )
    assert raised.value is error


@pytest.mark.asyncio
async def test_threads_start_on_demand_up_to_the_configured_size(
    pool_sizes: Callable[..., None],
) -> None:
    pool_sizes(chat=3, datasheet=2, cleanup=1)
    lock, running, peak = threading.Lock(), 0, 0

    def work() -> None:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with lock:
            running -= 1

    for pool, size in zip(BlockingPool, (3, 2, 1), strict=True):
        for _ in range(3):
            await run_blocking(pool, lambda: None)
            await asyncio.sleep(0.01)
        assert len(get_executor(pool)._threads) == 1
        peak = 0
        await asyncio.gather(*(run_blocking(pool, work) for _ in range(10)))
        assert peak == len(get_executor(pool)._threads) == size


def test_lambda_handler_can_use_the_pools_on_every_request(
    pool_sizes: Callable[..., None],
) -> None:
    event = {
        "version": "2.0",
        "routeKey": "POST /chat",
        "rawPath": "/chat",
        "rawQueryString": "",
        "headers": {"content-type": "application/json", "x-api-key": "test-chat-key"},
        "requestContext": {
            "http": {"method": "POST", "path": "/chat", "sourceIp": "127.0.0.1"}
        },
        "body": '{"message": "Que es un panel solar?"}',
        "isBase64Encoded": False,
    }
    context = MagicMock()
    context.get_remaining_time_in_millis.return_value = 25_000
    with patch(
        "backend.main.llm_client.get_llm_response_with_tools",
        return_value=make_llm_response(text="[INTENT: FAQ] Un panel."),
    ):
        responses = [backend_main.handler(event, context) for _ in range(2)]
    assert [response["statusCode"] for response in responses] == [200, 200]
    assert all("Un panel." in response["body"] for response in responses)


def test_process_exit_waits_for_started_calls() -> None:
    script = (
        "import asyncio, time\n"
        "from backend.app.blocking_pools import BlockingPool, run_blocking\n"
        "def work():\n"
        "    time.sleep(0.3)\n"
        "    print('done')\n"
        "async def main():\n"
        "    asyncio.create_task(run_blocking(BlockingPool.CLEANUP, work))\n"
        "    await asyncio.sleep(0.05)\n"
        "asyncio.run(main())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert (result.returncode, result.stdout.strip()) == (0, "done")
