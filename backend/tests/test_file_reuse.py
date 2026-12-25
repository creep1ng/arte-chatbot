"""Tests for reusing catalog PDFs already uploaded to OpenAI."""

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import httpx
import pytest
from botocore.exceptions import ClientError
from openai import OpenAI

import backend.main as backend_main
from backend.app.dynamodb_state_repository import DynamoDBStateRepository
from backend.app.file_input_budget import ContextBudgetError
from backend.app.file_inputs import FileInputsClient, FileUploadError
from backend.app.file_registry import (
    RECORD_SAFETY_SECONDS,
    DynamoDBFileRegistry,
    FileRecord,
    InMemoryFileRegistry,
    UploadFlights,
    record_expiry,
    registry_scope,
)
from backend.app.llm_client import LLMClient, LLMServiceError
from backend.app.request_deadline import RequestDeadline, RequestDeadlineExceeded
from backend.app.s3_client import S3Client, S3DownloadError

KEY = "raw/paneles/secret-route.pdf"
OTHER_KEY = "raw/paneles/other-route.pdf"
PDF = b"%PDF-1.4 first version"


class FakeOpenAI:
    """Records every HTTP call; answers only for files that still exist."""

    def __init__(self) -> None:
        self.ops: list[str] = []
        self.bodies: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.input_tokens = 100
        self.count_checks_file = False
        self.upload_error = 0
        self.upload_seconds = 0.0
        self.created = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body, path = request.read(), request.url.path
        if path.endswith("/files"):
            return self._upload(body)
        if request.method == "DELETE":
            self.ops.append("delete")
            file_id = path.rsplit("/", 1)[-1]
            self.files.pop(file_id, None)
            return httpx.Response(
                200, json={"id": file_id, "object": "file", "deleted": True}
            )
        payload = json.loads(body)
        self.bodies.append(payload)
        is_missing = payload["input"][0]["content"][0]["file_id"] not in self.files
        error = httpx.Response(404, json={"error": {"message": "secret-body"}})
        if path.endswith("/input_tokens"):
            self.ops.append("count")
            if is_missing and self.count_checks_file:
                return error
            return httpx.Response(
                200,
                json={
                    "object": "response.input_tokens",
                    "input_tokens": self.input_tokens,
                },
            )
        self.ops.append("answer")
        if is_missing:
            return error
        content = {"type": "output_text", "text": "460 W", "annotations": []}
        message = {
            "type": "message",
            "id": "m",
            "role": "assistant",
            "status": "completed",
            "content": [content],
        }
        return httpx.Response(
            200,
            json={
                "id": "r",
                "object": "response",
                "status": "completed",
                "model": "gpt-5.4-nano",
                "output": [message],
            },
        )

    def _upload(self, body: bytes) -> httpx.Response:
        self.ops.append("upload")
        time.sleep(self.upload_seconds)
        assert re.search(rb'name="expires_after\[seconds\]"\s+3600\s', body)
        assert re.search(rb'name="expires_after\[anchor\]"\s+created_at\s', body)
        if self.upload_error:
            self.upload_error -= 1
            return httpx.Response(500, json={"error": {"message": "secret-body"}})
        self.created += 1
        file_id = f"file-secret-{self.created}"
        self.files[file_id] = body
        return httpx.Response(200, json={"id": file_id, "object": "file"})


class FakeS3:
    """boto3 S3 client stand-in with ETags and conditional GET."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {KEY: PDF, OTHER_KEY: b"%PDF-1.4 other"}
        self.gets: list[str] = []

    def get_object(
        self, Bucket: str, Key: str, IfNoneMatch: Optional[str] = None
    ) -> dict[str, Any]:
        if Key not in self.objects:
            self.gets.append("missing")
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        data = self.objects[Key]
        etag = f'"etag-{hash(data)}"'
        if IfNoneMatch == etag:
            self.gets.append("unchanged")
            raise ClientError(
                {
                    "Error": {"Code": "304"},
                    "ResponseMetadata": {"HTTPStatusCode": 304},
                },
                "GetObject",
            )
        self.gets.append("body")
        return {"Body": BytesIO(data), "ETag": etag, "ContentLength": len(data)}


class FakeTable:
    """DynamoDB table whose low-level client is the table itself."""

    name = "state"

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.meta = SimpleNamespace(client=self)

    def get_item(self, *, TableName: str, Key: dict[str, str], **_: Any) -> dict:
        assert TableName == self.name
        item = self.items.get(Key["PK"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, *, TableName: str, Item: dict[str, Any]) -> None:
        self.items[Item["PK"]] = Item

    def delete_item(
        self,
        *,
        TableName: str,
        Key: dict[str, str],
        ConditionExpression: str,
        ExpressionAttributeValues: dict[str, str],
    ) -> None:
        assert ConditionExpression == "file_id = :file_id"
        item = self.items.get(Key["PK"], {})
        if item.get("file_id") != ExpressionAttributeValues[":file_id"]:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "DeleteItem"
            )
        del self.items[Key["PK"]]


class Bench:
    """The real datasheet step running on fake S3 and OpenAI."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.openai, self.s3 = FakeOpenAI(), FakeS3()
        sdk = OpenAI(
            api_key="sk-test",
            base_url="http://openai.test/v1",
            http_client=httpx.Client(transport=httpx.MockTransport(self.openai)),
        )
        self.files = FileInputsClient(api_key="sk-test")
        self.files._client = sdk
        self.llm = LLMClient(api_key="sk-test", model="gpt-5.4-nano")
        self.llm._openai_client = sdk
        self.s3_client = S3Client(bucket_name="bucket")
        monkeypatch.setattr(self.s3_client, "_client_for_timeout", lambda _: self.s3)
        self.catalog = MagicMock()
        self.catalog.contains_ruta_s3.return_value = True
        monkeypatch.setattr(backend_main, "get_catalog", lambda **_: self.catalog)
        monkeypatch.setattr(backend_main, "upload_flights", UploadFlights())
        self.monkeypatch = monkeypatch
        self.use(InMemoryFileRegistry())

    def use(self, registry: Any) -> None:
        self.registry = registry
        self.monkeypatch.setattr(backend_main, "file_registry", registry)

    async def ask(
        self, key: str = KEY, deadline: Optional[RequestDeadline] = None, **extra: str
    ) -> tuple[Any, list[str]]:
        arguments = json.dumps({"ruta_s3": key, **extra})
        return await backend_main._process_leer_ficha_tecnica(
            tool_call={
                "function": {"name": "leer_ficha_tecnica", "arguments": arguments}
            },
            user_message="potencia?",
            session_id="session",
            llm_client=self.llm,
            s3_client=self.s3_client,
            file_inputs_client=self.files,
            deadline=deadline,
        )

    def take_ops(self) -> list[str]:
        ops, self.openai.ops = self.openai.ops, []
        return ops


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Iterator[Bench]:
    yield Bench(monkeypatch)


def _record(file_id: str = "file-1", expires_in: float = 60) -> FileRecord:
    return FileRecord('"etag"', file_id, 10, int(time.time() + expires_in))


# --- The win ---


@pytest.mark.asyncio
async def test_repeated_question_only_counts_and_answers(bench: Bench) -> None:
    first, sources = await bench.ask()
    assert bench.take_ops() == ["upload", "count", "answer"]

    for _ in range(3):
        again, again_sources = await bench.ask()
        assert bench.take_ops() == ["count", "answer"]
        assert (again.text, again_sources) == (first.text, sources) == ("460 W", [KEY])
    assert bench.s3.gets == ["body", "unchanged", "unchanged", "unchanged"]


@pytest.mark.asyncio
async def test_fresh_process_reuses_the_shared_record(bench: Bench) -> None:
    table = FakeTable()
    bench.use(DynamoDBFileRegistry(table, "scope", "prod"))
    await bench.ask()
    bench.take_ops()

    bench.use(DynamoDBFileRegistry(table, "scope", "prod"))
    bench.monkeypatch.setattr(backend_main, "upload_flights", UploadFlights())
    await bench.ask()
    assert bench.take_ops() == ["count", "answer"]


@pytest.mark.asyncio
async def test_concurrent_questions_share_one_upload(bench: Bench) -> None:
    bench.openai.upload_seconds = 0.1
    results = await asyncio.gather(*(bench.ask() for _ in range(5)))
    ops = bench.take_ops()
    assert [r[0].text for r in results] == ["460 W"] * 5
    assert (ops.count("upload"), ops.count("count"), ops.count("answer")) == (1, 5, 5)
    assert "delete" not in ops


def test_threads_with_their_own_event_loops_share_one_upload(bench: Bench) -> None:
    bench.openai.upload_seconds = 0.1
    with ThreadPoolExecutor(5) as pool:
        futures = [pool.submit(lambda: asyncio.run(bench.ask())) for _ in range(5)]
        assert [f.result()[0].text for f in futures] == ["460 W"] * 5
    assert bench.take_ops().count("upload") == 1


@pytest.mark.asyncio
async def test_failed_shared_upload_does_not_fail_the_others(bench: Bench) -> None:
    bench.openai.upload_seconds, bench.openai.upload_error = 0.1, 1
    results = await asyncio.gather(
        *(bench.ask() for _ in range(3)), return_exceptions=True
    )
    failed = [r for r in results if isinstance(r, FileUploadError)]
    answered = [r for r in results if isinstance(r, tuple)]
    assert (len(failed), len(answered)) == (1, 2)
    # The two that were waiting agree on one new upload.
    assert bench.take_ops().count("upload") == 2 and len(bench.openai.files) == 1


@pytest.mark.asyncio
async def test_stalled_shared_upload_leaves_time_for_our_own(bench: Bench) -> None:
    data = bench.s3.objects[KEY]
    flight_key = (KEY, f'"etag-{hash(data)}"')
    _, is_leader = backend_main.upload_flights.join(flight_key)
    assert is_leader
    deadline = RequestDeadline.from_budget(1.0, 0.1, 0.1, 0.01)
    result, _ = await bench.ask(deadline=deadline)
    assert result.text == "460 W"
    assert bench.take_ops() == ["upload", "count", "answer"]


# --- Several reads of one PDF inside the same request ---


@pytest.mark.asyncio
async def test_parallel_reads_of_one_request_share_the_file(bench: Bench) -> None:
    bench.openai.upload_seconds = 0.1
    deadline = RequestDeadline.from_budget(5.0, 0.1, 0.1, 0.01)
    for expected_uploads in (1, 0):
        results = await asyncio.gather(*(bench.ask(deadline=deadline) for _ in "1234"))
        assert [r[0].text for r in results] == ["460 W"] * 4
        ops = bench.take_ops()
        assert (ops.count("upload"), ops.count("count")) == (expected_uploads, 4)
        assert "delete" not in ops


@pytest.mark.asyncio
async def test_parallel_reads_replace_a_missing_file_once(bench: Bench) -> None:
    await bench.ask()
    bench.openai.files.clear()
    bench.take_ops()
    bench.openai.upload_seconds = 0.1
    results = await asyncio.gather(*(bench.ask() for _ in range(4)))
    assert [r[0].text for r in results] == ["460 W"] * 4
    assert bench.take_ops().count("upload") == 1 and len(bench.openai.files) == 1


@pytest.mark.parametrize("ending", ["cancelled", "timeout"])
@pytest.mark.asyncio
async def test_read_that_stops_early_does_not_fail_its_siblings(
    bench: Bench, ending: str
) -> None:
    bench.openai.upload_seconds = 0.3
    short = RequestDeadline.from_budget(0.35, 0.1, 0.1, 0.01)
    first = asyncio.create_task(
        bench.ask(deadline=short if ending == "timeout" else None)
    )
    while "upload" not in bench.openai.ops:
        await asyncio.sleep(0.005)
    siblings = [asyncio.create_task(bench.ask()) for _ in range(3)]
    await asyncio.sleep(0.05)
    if ending == "cancelled":
        first.cancel()

    results = await asyncio.gather(first, *siblings, return_exceptions=True)
    expected = (
        asyncio.CancelledError if ending == "cancelled" else RequestDeadlineExceeded
    )
    assert isinstance(results[0], expected)
    assert [r[0].text for r in results[1:]] == ["460 W"] * 3
    ops = bench.take_ops()
    # The abandoned upload finishes on its own; only its expiry removes it.
    assert ops.count("upload") == 2 and "delete" not in ops


@pytest.mark.asyncio
async def test_waiting_read_can_be_cancelled_without_side_effects(
    bench: Bench,
) -> None:
    bench.openai.upload_seconds = 0.2
    first = asyncio.create_task(bench.ask())
    while "upload" not in bench.openai.ops:
        await asyncio.sleep(0.005)
    waiting = asyncio.create_task(bench.ask())
    await asyncio.sleep(0.05)
    waiting.cancel()
    assert (await first)[0].text == "460 W"
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert bench.take_ops() == ["upload", "count", "answer"]


@pytest.mark.asyncio
async def test_unshared_files_are_deleted_only_by_their_own_read(bench: Bench) -> None:
    bench.use(SimpleNamespace(get=MagicMock(side_effect=RuntimeError("down"))))
    results = await asyncio.gather(*(bench.ask() for _ in range(4)))
    # FakeOpenAI rejects an answer whose file was already deleted.
    assert [r[0].text for r in results] == ["460 W"] * 4
    ops = bench.take_ops()
    assert ops.count("upload") == ops.count("delete") == 4
    assert bench.openai.files == {}


# --- Never an old or foreign document ---


@pytest.mark.asyncio
async def test_replaced_pdf_is_uploaded_again(bench: Bench) -> None:
    await bench.ask()
    bench.s3.objects[KEY] = b"%PDF-1.4 second version"
    bench.take_ops()

    await bench.ask()
    assert bench.take_ops() == ["upload", "count", "answer"]
    used = bench.openai.bodies[-1]["input"][0]["content"][0]["file_id"]
    assert b"second version" in bench.openai.files[used]
    await bench.ask()
    assert bench.take_ops() == ["count", "answer"]


@pytest.mark.asyncio
async def test_unreachable_s3_never_answers_from_the_old_copy(bench: Bench) -> None:
    await bench.ask()
    bench.take_ops()
    del bench.s3.objects[KEY]
    with pytest.raises(S3DownloadError):
        await bench.ask()
    assert bench.take_ops() == []


@pytest.mark.asyncio
async def test_fallback_pdf_is_recorded_only_under_its_own_key(bench: Bench) -> None:
    missing = "raw/paneles/missing.pdf"
    bench.catalog.search.return_value = [SimpleNamespace(ruta_s3=OTHER_KEY)]

    _, sources = await bench.ask(missing, categoria="paneles")
    assert sources == [OTHER_KEY]
    assert bench.registry.get(missing) is None
    assert bench.registry.get(OTHER_KEY) is not None

    bench.take_ops()
    bench.s3.objects[missing] = b"%PDF-1.4 now it exists"
    _, sources = await bench.ask(missing, categoria="paneles")
    assert sources == [missing]
    assert bench.take_ops() == ["upload", "count", "answer"]


# --- Files that OpenAI no longer has ---


@pytest.mark.parametrize("count_checks_file", [True, False])
@pytest.mark.asyncio
async def test_file_missing_at_openai_is_uploaded_again_once(
    bench: Bench, count_checks_file: bool
) -> None:
    await bench.ask()
    bench.openai.files.clear()
    bench.openai.count_checks_file = count_checks_file
    bench.take_ops()

    result, _ = await bench.ask()
    rejected = ["count"] if count_checks_file else ["count", "answer"]
    assert result.text == "460 W"
    assert bench.take_ops() == [*rejected, "upload", "count", "answer"]
    await bench.ask()
    assert bench.take_ops() == ["count", "answer"]


@pytest.mark.asyncio
async def test_second_rejection_is_not_retried(bench: Bench) -> None:
    await bench.ask()
    bench.openai.files = MagicMock(__contains__=lambda *_: False)
    bench.take_ops()
    with pytest.raises(LLMServiceError):
        await bench.ask()
    assert bench.take_ops().count("upload") == 1


@pytest.mark.asyncio
async def test_rejected_file_is_not_reused_when_it_cannot_be_forgotten(
    bench: Bench,
) -> None:
    await bench.ask()
    bench.openai.files.clear()
    bench.registry.forget = MagicMock(side_effect=RuntimeError("down"))
    result, _ = await bench.ask()
    assert result.text == "460 W"


@pytest.mark.asyncio
async def test_retry_stays_within_the_same_deadline(bench: Bench) -> None:
    await bench.ask()
    bench.openai.files.clear()
    bench.take_ops()
    now = [0.0]
    deadline = RequestDeadline.from_budget(10.0, 1.0, 3.0, 1.0, clock=lambda: now[0])
    forget = bench.registry.forget

    def slow_forget(*args: str) -> None:
        now[0] = 5.5  # 0.5 s of work left, below the admission margin
        forget(*args)

    bench.registry.forget = slow_forget
    with pytest.raises(RequestDeadlineExceeded):
        await bench.ask(deadline=deadline)
    assert "upload" not in bench.take_ops()


# --- A failing registry ---


@pytest.mark.parametrize("failure", ["error", "hang"])
@pytest.mark.asyncio
async def test_unavailable_registry_keeps_the_normal_path(
    bench: Bench, failure: str
) -> None:
    def broken(*_: Any) -> None:
        if failure == "hang":
            time.sleep(0.3)
        raise RuntimeError("secret-dynamo-error")

    bench.monkeypatch.setattr(backend_main, "FILE_REGISTRY_TIMEOUT_SECONDS", 0.05)
    bench.use(SimpleNamespace(get=broken, put=broken, forget=broken))
    result, _ = await bench.ask()
    assert result.text == "460 W"
    # Nobody else can use this file, so it is deleted after the answer.
    assert bench.take_ops() == ["upload", "count", "answer", "delete"]
    assert bench.openai.files == {}


@pytest.mark.asyncio
async def test_stuck_registry_calls_do_not_take_the_shared_threads(
    bench: Bench,
) -> None:
    release = threading.Event()
    executor = ThreadPoolExecutor(2)
    bench.monkeypatch.setattr(backend_main, "file_registry_executor", executor)
    bench.monkeypatch.setattr(backend_main, "FILE_REGISTRY_TIMEOUT_SECONDS", 0.05)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
    bench.use(SimpleNamespace(get=lambda _: release.wait(10)))
    try:
        for _ in range(4):
            deadline = RequestDeadline.from_budget(1.5, 0.1, 0.1, 0.01)
            result, _ = await bench.ask(deadline=deadline)
            assert result.text == "460 W"
    finally:
        release.set()
        executor.shutdown()


@pytest.mark.asyncio
async def test_file_that_could_not_be_recorded_still_expires(bench: Bench) -> None:
    bench.registry.put = MagicMock(side_effect=RuntimeError("down"))
    result, _ = await bench.ask()
    assert result.text == "460 W"
    # FakeOpenAI checks that every upload carries expires_after.
    assert bench.take_ops() == ["upload", "count", "answer"]


# --- Guarantees that stay as before ---


@pytest.mark.asyncio
async def test_reused_file_keeps_the_exact_count_as_a_gate(bench: Bench) -> None:
    await bench.ask()
    bench.take_ops()
    bench.openai.input_tokens = 1_000_000
    with pytest.raises(ContextBudgetError, match="input_tokens_exceed_limit"):
        await bench.ask()
    assert bench.take_ops() == ["count"]


@pytest.mark.asyncio
async def test_payload_only_changes_the_file_id(bench: Bench) -> None:
    await bench.ask()
    await bench.ask()
    bench.s3.objects[KEY] = b"%PDF-1.4 second version"
    await bench.ask()
    answers = [json.dumps(b) for b in bench.openai.bodies if "max_output_tokens" in b]
    assert answers[0] == answers[1]
    assert answers[2] == answers[0].replace("file-secret-1", "file-secret-2")
    assert set(json.loads(answers[0])) == {
        "model",
        "instructions",
        "input",
        "max_output_tokens",
        "reasoning",
        "prompt_cache_key",
    }


@pytest.mark.asyncio
async def test_size_cap_applies_to_new_and_reused_files(bench: Bench) -> None:
    bench.s3.objects[OTHER_KEY] = b"%PDF" + b"x" * (5 * 1024 * 1024)
    with pytest.raises(ContextBudgetError, match="file_size_exceeds_limit"):
        await bench.ask(OTHER_KEY)
    assert bench.take_ops() == []

    await bench.ask()
    bench.take_ops()
    settings = MagicMock(wraps=backend_main.settings)
    settings.context_file_input_max_bytes = len(PDF) - 1
    bench.monkeypatch.setattr(backend_main, "settings", settings)
    deadline = RequestDeadline.from_budget(25.0, 2.0, 3.0, 1.0)
    with pytest.raises(ContextBudgetError, match="file_size_exceeds_limit"):
        await bench.ask(deadline=deadline)
    assert bench.take_ops() == []


@pytest.mark.asyncio
async def test_object_that_is_not_a_pdf_is_never_uploaded(bench: Bench) -> None:
    bench.s3.objects[KEY] = b"<html>"
    with pytest.raises(S3DownloadError):
        await bench.ask()
    assert bench.take_ops() == []
    assert bench.registry.get(KEY) is None


@pytest.mark.asyncio
async def test_logs_have_no_paths_ids_or_error_bodies(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("backend.main", "backend.app.llm_client", "backend.app.file_inputs"):
        caplog.set_level(logging.DEBUG, logger=name)
    await bench.ask()
    await bench.ask()
    bench.openai.files.clear()
    bench.registry.forget = MagicMock(side_effect=RuntimeError("secret-dynamo"))
    await bench.ask()
    assert "File Input reused file rejected: action=upload_again" in caplog.text
    assert "File Input registry unavailable: error_type=RuntimeError" in caplog.text
    app_logs = "\n".join(
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("backend.") and r.name != "backend.app.s3_client"
    )
    assert "secret" not in app_logs and "etag" not in app_logs


# --- Registry ---


def test_record_stops_being_used_before_openai_deletes_the_file() -> None:
    assert record_expiry(1000.9, 3600) == 1000 + 3600 - RECORD_SAFETY_SECONDS


def test_memory_registry_is_bounded_and_expires() -> None:
    registry = InMemoryFileRegistry(max_records=2)
    for key in ("a", "b"):
        registry.put(key, _record())
    registry.get("a")
    registry.put("c", _record())
    assert registry.get("b") is None
    assert registry.get("a") is not None and registry.get("c") is not None

    registry.put("a", _record(expires_in=-1))
    assert registry.get("a") is None


@pytest.mark.parametrize("kind", ["memory", "dynamodb"])
def test_forget_only_drops_the_rejected_file(kind: str) -> None:
    registry = (
        InMemoryFileRegistry()
        if kind == "memory"
        else DynamoDBFileRegistry(FakeTable(), "scope")
    )
    registry.put("a", _record("file-new"))
    registry.forget("a", "file-old")
    assert registry.get("a") == _record("file-new")
    registry.forget("a", "file-new")
    assert registry.get("a") is None


def test_dynamodb_records_are_isolated_and_expire() -> None:
    table = FakeTable()
    prod = DynamoDBFileRegistry(table, "scope", "prod")
    prod.put(KEY, _record())
    assert list(table.items) == [f"prod#FILE#scope#{KEY}"]
    assert table.items[f"prod#FILE#scope#{KEY}"]["expires_at"] > time.time()
    assert prod.get(KEY) == _record()
    assert DynamoDBFileRegistry(table, "scope", "staging").get(KEY) is None
    assert DynamoDBFileRegistry(table, "other", "prod").get(KEY) is None

    prod.put(KEY, _record(expires_in=-1))  # DynamoDB has not removed it yet
    assert prod.get(KEY) is None


def test_scope_depends_on_account_and_hides_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = registry_scope("sk-secret", "bucket")
    assert "secret" not in scope and scope == registry_scope("sk-secret", "bucket")
    assert scope != registry_scope("sk-other", "bucket")
    assert scope != registry_scope("sk-secret", "other")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "other-project")
    assert scope != registry_scope("sk-secret", "bucket")


def test_registry_follows_the_state_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_main, "state_repository", None)
    assert isinstance(backend_main._build_file_registry(), InMemoryFileRegistry)
    repository = DynamoDBStateRepository(table=FakeTable())
    monkeypatch.setattr(backend_main, "state_repository", repository)
    assert isinstance(backend_main._build_file_registry(), DynamoDBFileRegistry)
