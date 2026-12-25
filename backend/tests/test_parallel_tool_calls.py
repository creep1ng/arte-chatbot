"""Tool calls of one model turn run concurrently without changing what they return."""

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, Optional
from unittest.mock import MagicMock, patch

import pytest

import backend.main as backend_main
from backend.app.blocking_pools import BlockingPool, get_executor
from backend.app.file_inputs import FileUploadError
from backend.app.llm_client import LLMServiceError
from backend.app.request_deadline import RequestDeadline, RequestDeadlineExceeded
from backend.app.s3_client import S3DownloadError
from backend.app.session import session_manager
from backend.tests.conftest import make_llm_response

GENERIC_ERROR = (
    "Ocurrió un error al procesar tu solicitud. Por favor, intenta más tarde."
)
UPLOAD_ERROR = (
    "Lo siento, tuve problemas al procesar la ficha técnica. "
    "Por favor, intenta novamente o contacta al equipo de ventas."
)
S3_ERROR = (
    "Lo siento, no pude acceder a la ficha técnica del producto solicitado. "
    "El archivo no está disponible en nuestro catálogo. Por favor, contacta al "
    "equipo de ventas para más información."
)


def _sheet(name: str) -> dict[str, Any]:
    arguments = json.dumps({"ruta_s3": f"raw/paneles/{name}.pdf"})
    function = {"name": "leer_ficha_tecnica", "arguments": arguments}
    return {"id": f"call-{name}", "function": function}


def _search() -> dict[str, Any]:
    arguments = json.dumps({"categoria": "paneles"})
    return {
        "id": "call-s",
        "function": {"name": "buscar_producto", "arguments": arguments},
    }


class Upstream:
    """In-memory S3 and OpenAI that records running calls and live files."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.live: set[str] = set()
        self.uploaded: list[str] = []
        self.deleted: list[str] = []
        self.running = self.max_running = 0
        self.answer: Callable[[str], None] = lambda name: None
        self.download_error: dict[str, Exception] = {}
        self.upload_error: dict[str, Exception] = {}
        self.s3, self.files, self.llm = MagicMock(), MagicMock(), MagicMock()
        self.llm.model = backend_main.llm_client.model
        self.s3.download_pdf.side_effect = self._download
        self.files.upload_pdf.side_effect = self._upload
        self.files.delete_file.side_effect = self._delete
        self.llm.get_llm_response_with_file.side_effect = self._answer

    def _download(self, key: str, timeout_seconds: float) -> bytes:
        name = key.rsplit("/", 1)[-1].removesuffix(".pdf")
        if name in self.download_error:
            raise self.download_error[name]
        return b"%PDF" + name.encode()

    def _upload(self, pdf: bytes, filename: str, timeout_seconds: float) -> str:
        name = filename.removesuffix(".pdf")
        if name in self.upload_error:
            raise self.upload_error[name]
        with self.lock:
            file_id = f"file-{len(self.uploaded)}-{name}"
            self.uploaded.append(file_id)
            self.live.add(file_id)
        return file_id

    def _delete(self, file_id: str, timeout_seconds: float) -> None:
        with self.lock:
            self.deleted.append(file_id)
            self.live.discard(file_id)

    def _answer(self, *, file_id: str, **_: Any) -> Any:
        name = file_id.split("-", 2)[2]
        with self.lock:
            assert file_id in self.live
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        try:
            self.answer(name)
        finally:
            with self.lock:
                self.running -= 1
        number = int(name.lstrip("p"))
        return make_llm_response(f"Respuesta {name}", None, 10**number, 1, 2)

    async def ask(
        self,
        *calls: dict[str, Any],
        deadline: Optional[RequestDeadline] = None,
        session: str = "parallel",
    ) -> backend_main.ChatResponse:
        turns = [make_llm_response("", list(calls)), make_llm_response("Final")]
        self.llm.get_llm_response_with_tools.side_effect = turns
        return await backend_main._process_chat_message(
            session, "compara", self.llm, self.s3, self.files, deadline=deadline
        )


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    with patch("backend.main.get_catalog") as catalog:
        catalog.return_value.contains_ruta_s3.return_value = True
        yield Upstream()


def _finish_in_reverse(count: int) -> Callable[[str], None]:
    """Make p<count-1> answer first and p0 last; needs all of them running."""
    done = [threading.Event() for _ in range(count + 1)]
    done[count].set()

    def answer(name: str) -> None:
        number = int(name.lstrip("p"))
        assert done[number + 1].wait(5), "tool calls did not overlap"
        done[number].set()

    return answer


@pytest.mark.asyncio
async def test_calls_overlap_and_keep_the_order_the_model_asked_for(
    upstream: Upstream,
) -> None:
    upstream.answer = _finish_in_reverse(4)
    data = await upstream.ask(*(_sheet(f"p{n}") for n in range(4)))

    assert upstream.max_running == 4
    assert data.response == "\n\n".join(f"Respuesta p{n}" for n in range(4))
    paths = [f"raw/paneles/p{n}.pdf" for n in range(4)]
    assert [source.ruta for source in data.source_documents] == paths
    assert (data.input_tokens, data.output_tokens, data.total_tokens) == (1111, 4, 8)
    turn = session_manager.get_history("parallel")[-1]
    assert turn.answer == data.response and turn.source_documents == paths
    assert len(upstream.deleted) == 4 and not upstream.live


@pytest.mark.asyncio
async def test_results_reach_the_next_llm_call_in_order(upstream: Upstream) -> None:
    upstream.download_error["p1"] = S3DownloadError("raw/paneles/p1.pdf")

    def slow_search(**_: Any) -> str:
        time.sleep(0.05)
        return "Encontrados: 3"

    with patch("backend.main._process_buscar_producto", side_effect=slow_search):
        data = await upstream.ask(_search(), _sheet("p1"))
    follow_up = upstream.llm.get_llm_response_with_tools.call_args.kwargs["message"]
    assert (
        "## Resultado de buscar_producto:\nEncontrados: 3\n\n"
        f"## Resultado de leer_ficha_tecnica:\n{S3_ERROR}\n" in follow_up
    )
    assert data.response == "Final"


@pytest.mark.asyncio
async def test_failed_calls_neither_cancel_nor_hide_the_others(
    upstream: Upstream,
) -> None:
    upstream.download_error["p1"] = S3DownloadError("gone")
    upstream.upload_error["p2"] = FileUploadError("rejected")

    def answer(name: str) -> None:
        if name == "p0":
            raise LLMServiceError("failed")
        time.sleep(0.1)

    upstream.answer = answer
    data = await upstream.ask(*(_sheet(f"p{n}") for n in range(4)))

    assert data.response == "Respuesta p3" and data.input_tokens == 1000
    assert [source.ruta for source in data.source_documents] == ["raw/paneles/p3.pdf"]
    assert len(upstream.uploaded) == len(upstream.deleted) == 2 and not upstream.live


@pytest.mark.asyncio
async def test_all_failed_turn_lists_every_error_in_order(upstream: Upstream) -> None:
    upstream.download_error["p1"] = S3DownloadError("gone")
    upstream.upload_error["p2"] = FileUploadError("rejected")
    upstream.answer = MagicMock(side_effect=LLMServiceError("failed"))
    data = await upstream.ask(_sheet("p0"), _sheet("p1"), _sheet("p2"))

    errors = (GENERIC_ERROR, S3_ERROR, UPLOAD_ERROR)
    assert data.response == "\n".join(f"- leer_ficha_tecnica: {e}" for e in errors)
    assert data.source_documents == [] and data.intent_type is None
    assert upstream.llm.get_llm_response_with_tools.call_count == 1
    assert not upstream.live


@pytest.mark.asyncio
async def test_deadline_keeps_tokens_cleans_up_and_starts_nothing_else(
    upstream: Upstream,
) -> None:
    release = threading.Event()

    def answer(name: str) -> None:
        if name != "p0":
            release.wait(3)

    upstream.answer = answer
    deadline = RequestDeadline.from_budget(2.0, 0.2, 0.8, 0.01)
    try:
        # p0 frees its worker for p4; p5 is still queued when time runs out.
        data = await upstream.ask(
            *(_sheet(f"p{n}") for n in range(6)), deadline=deadline
        )
        assert time.monotonic() < deadline.hard_at
    finally:
        release.set()
    assert (data.intent_type, data.source_documents) == ("request_timeout", [])
    assert (data.input_tokens, data.output_tokens, data.total_tokens) == (1, 1, 2)
    assert len(upstream.uploaded) == 5 and not upstream.live


@pytest.mark.asyncio
async def test_early_timeout_lets_siblings_finish_but_starts_nothing_else() -> None:
    started: list[str] = []

    async def run(tool_call: dict[str, Any]) -> backend_main._ToolOutcome:
        started.append(tool_call["id"])
        await asyncio.sleep(0)
        if tool_call["id"] == "call-p0":
            raise RequestDeadlineExceeded("file_llm")
        await asyncio.sleep(0.01)
        return backend_main._ToolOutcome({"id": tool_call["id"]})

    calls = [_sheet(f"p{n}") for n in range(6)]
    outcomes, error = await backend_main._run_tool_calls(calls, run)
    assert isinstance(error, RequestDeadlineExceeded)
    assert started == [f"call-p{n}" for n in range(4)]
    assert [outcome.result["id"] for outcome in outcomes] == started[1:]


@pytest.mark.asyncio
async def test_cancelled_request_deletes_every_file(upstream: Upstream) -> None:
    release, started = threading.Event(), threading.Barrier(4)

    def answer(name: str) -> None:
        started.wait(5)
        release.wait(5)

    upstream.answer = answer
    task = asyncio.create_task(upstream.ask(*(_sheet(f"p{n}") for n in range(3))))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(upstream.deleted) == 3 and not upstream.live
    finally:
        release.set()


@pytest.mark.asyncio
async def test_same_datasheet_twice_uses_two_independent_files(
    upstream: Upstream,
) -> None:
    both = threading.Barrier(2)
    upstream.answer = lambda name: both.wait(5) and None
    data = await upstream.ask(_sheet("p1"), _sheet("p1"))
    assert data.response == "Respuesta p1\n\nRespuesta p1" and data.num_sources == 2
    assert len(set(upstream.uploaded)) == 2
    assert sorted(upstream.deleted) == sorted(upstream.uploaded)


@pytest.mark.asyncio
async def test_calls_are_capped_per_turn_and_all_answered(upstream: Upstream) -> None:
    upstream.answer = lambda name: time.sleep(0.1)
    data = await upstream.ask(*(_sheet(f"p{n}") for n in range(8)))
    assert data.response == "\n\n".join(f"Respuesta p{n}" for n in range(8))
    assert upstream.max_running == backend_main.MAX_PARALLEL_TOOL_CALLS == 4


@pytest.mark.asyncio
async def test_busy_users_do_not_hold_up_other_turns_or_deletes(
    upstream: Upstream,
) -> None:
    release = threading.Event()
    default_pool = [
        asyncio.create_task(asyncio.to_thread(release.wait)) for _ in range(40)
    ]
    await asyncio.sleep(0.05)
    try:
        data = await asyncio.wait_for(upstream.ask(_sheet("p0"), _sheet("p1")), 5)
        assert data.num_sources == 2

        slow_calls = [
            get_executor(pool).submit(release.wait)
            for pool in (BlockingPool.CHAT, BlockingPool.DATASHEET)
            for _ in range(100)
        ]
        upstream.live.add("file-9-p9")
        deadline = RequestDeadline.from_budget(2.0, 0.1, 0.5, 0.01)
        await backend_main._cleanup_file(upstream.files, "file-9-p9", deadline, "r")
        assert not upstream.live
    finally:
        release.set()
        await asyncio.gather(*default_pool)
    for call in slow_calls:
        call.result(5)


@pytest.mark.asyncio
async def test_concurrent_file_input_logs_stay_sanitized(
    upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    upstream.download_error["p1"] = S3DownloadError("body-secret")
    upstream.answer = MagicMock(side_effect=LLMServiceError("body-secret"))
    with caplog.at_level(logging.DEBUG, logger="backend.main"):
        await upstream.ask(_sheet("p0"), _sheet("p1"), _sheet("p2"))
    lines = [r.getMessage() for r in caplog.records if r.name == "backend.main"]
    assert sum("Tool call failed" in line for line in lines) == 3
    for private in ("body-secret", "raw/paneles", "p0.pdf", "file-0", "call-p"):
        assert not any(private in line for line in lines)
