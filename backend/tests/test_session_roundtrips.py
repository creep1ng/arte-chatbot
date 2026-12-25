"""DynamoDB round trips of a plain /chat turn and the guarantees they must keep."""

import json
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from backend import main
from backend.app.auth import api_key_principal, verify_api_key
from backend.app.config import settings
from backend.app.dynamodb_state_repository import DynamoDBStateRepository
from backend.app.llm_client import LLMServiceError
from backend.app.rate_limit import rate_limiter
from backend.app.session import run_parallel, session_manager
from backend.app.state_repository import StaleProcessingOwnershipError, TokenTotals
from backend.tests.conftest import make_llm_response
from backend.tests.test_state_repository import FakeDynamoDBTable

API_KEY = "roundtrip-key"
PRINCIPAL = api_key_principal(API_KEY)
SESSION_ID = "stored-session"
PK = f"SESSION#{SESSION_ID}"

RATE = "update WINDOW"
BIND = "update META owner"
READS = {"get META", "query TURN"}
WRITES = {"put TURN", "update TOKENS"}
PROFILE = "update META profile"

BASIC_QUESTION = "Hola, ¿qué es un panel solar?"
EXPERT_QUESTION = "¿Cuál es el Voc del JinkoSolar 460W a 25°C?"


class RecordingTable(FakeDynamoDBTable):
    """Fake table that logs operations and can demand that some overlap."""

    def __init__(self) -> None:
        super().__init__()
        self.operations: list[str] = []
        self.conditions: list[Optional[str]] = []
        self.failing: set[str] = set()
        self._log_lock = threading.Lock()
        self._barriers: dict[str, threading.Barrier] = {}

    def expect_parallel(self, *groups: set[str]) -> None:
        """Make each operation of a group wait until the whole group has started."""
        for group in groups:
            barrier = threading.Barrier(len(group))
            self._barriers |= dict.fromkeys(group, barrier)

    def _record(self, operation: str) -> None:
        with self._log_lock:
            self.operations.append(operation)
        if operation in self._barriers:
            self._barriers[operation].wait(timeout=5)
        if operation in self.failing:
            raise ClientError({"Error": {"Code": "InternalServerError"}}, operation)

    def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
        self._record(f"get {Key['SK']}")
        return super().get_item(Key)

    def put_item(self, Item: dict[str, Any]) -> None:
        self._record(f"put {Item['SK'].split('#')[0]}")
        super().put_item(Item)

    def query(self, **kwargs: Any) -> dict[str, Any]:
        self._record("query TURN")
        return super().query(**kwargs)

    def transact_write_items(self, TransactItems: list[dict[str, Any]]) -> None:
        self._record(f"transact {next(iter(TransactItems[1]))}")
        super().transact_write_items(TransactItems)

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        operation = f"update {kwargs['Key']['SK'].split('#')[0]}"
        if operation == "update META":
            is_bind = "owner" in kwargs["UpdateExpression"]
            operation += " owner" if is_bind else " profile"
        if operation == BIND:
            self.conditions.append(kwargs.get("ConditionExpression"))
        self._record(operation)
        return super().update_item(**kwargs)

    def seed(
        self, turns: int, *, owner: str = PRINCIPAL, profile: str = "intermedio"
    ) -> None:
        """Store a session with ``turns`` previous turns."""
        self.items[(PK, "META")] = {
            "PK": PK,
            "SK": "META",
            "owner": owner,
            "profile": profile,
        }
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for number in range(turns):
            timestamp = (start + timedelta(seconds=number)).isoformat()
            self.items[(PK, f"TURN#{timestamp}")] = {
                "PK": PK,
                "SK": f"TURN#{timestamp}",
                "question": f"pregunta {number} ñ",
                "answer": f"respuesta {number}",
                "timestamp": timestamp,
                "source_documents": [f"raw/{number}.pdf"] if number % 2 else [],
            }

    def stored_turns(self) -> list[dict[str, Any]]:
        """Return every stored turn."""
        return [item for (_, sk), item in self.items.items() if sk.startswith("TURN#")]


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the LLM call and make token counting independent of the network."""
    mock = MagicMock(
        return_value=make_llm_response(
            text="[INTENT: FAQ] Respuesta",
            input_tokens=7,
            output_tokens=3,
            total_tokens=10,
        )
    )
    monkeypatch.setattr(main.llm_client, "get_llm_response_with_tools", mock)
    monkeypatch.setattr(
        "backend.app.context_budget.TiktokenTokenCounter",
        lambda _: SimpleNamespace(count=lambda text: len(text) // 4),
    )
    return mock


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Return an authenticated client that surfaces failures as responses."""
    monkeypatch.setattr(
        main.app, "dependency_overrides", {verify_api_key: lambda: API_KEY}
    )
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def table() -> Iterator[RecordingTable]:
    """Run the app in DynamoDB mode against a recording table."""
    fake = RecordingTable()
    repository = DynamoDBStateRepository(table=fake)
    session_manager.set_state_repository(repository)
    rate_limiter.set_state_repository(repository)
    yield fake
    session_manager.set_state_repository(None)
    rate_limiter.set_state_repository(None)


def _chat(
    client: TestClient, message: str, session_id: Optional[str] = SESSION_ID
) -> Any:
    return client.post("/chat", json={"message": message, "session_id": session_id})


def _assert_trips(table: RecordingTable, *trips: set[str]) -> None:
    """Check the operations, ignoring order only inside each parallel trip."""
    remaining = list(table.operations)
    for trip in trips:
        assert set(remaining[: len(trip)]) == trip, table.operations
        remaining = remaining[len(trip) :]
    assert remaining == [], table.operations


def test_first_turn_takes_three_trips(
    client: TestClient, table: RecordingTable, llm: MagicMock
) -> None:
    """Nothing is read for a session id the backend has just generated."""
    table.expect_parallel(WRITES | {PROFILE})

    response = _chat(client, BASIC_QUESTION, None)

    assert response.status_code == 200
    _assert_trips(table, {RATE}, {BIND}, WRITES | {PROFILE})
    assert table.conditions == ["attribute_not_exists(#owner) OR #owner = :owner"]


@pytest.mark.parametrize(
    ("turns", "writes"), [(1, WRITES | {PROFILE}), (2, WRITES), (19, WRITES)]
)
def test_later_turns_take_three_trips(
    client: TestClient,
    table: RecordingTable,
    llm: MagicMock,
    turns: int,
    writes: set[str],
) -> None:
    """Reads run together, and so do the writes."""
    table.seed(turns)
    table.expect_parallel(READS, writes)

    assert _chat(client, BASIC_QUESTION).status_code == 200
    _assert_trips(table, {RATE}, READS, writes)


def test_keyword_escalation_takes_three_trips(
    client: TestClient, table: RecordingTable, llm: MagicMock
) -> None:
    table.seed(19)
    table.expect_parallel(READS)

    assert _chat(client, "Quiero una cotización").json()["escalate"] is True
    _assert_trips(table, {RATE}, READS, {"put TURN"})
    llm.assert_not_called()


@pytest.mark.parametrize(
    ("turns", "turn_number", "greets"), [(0, 1, True), (3, 4, False), (30, 20, False)]
)
def test_greeting_and_conversation_log_add_no_reads(
    client: TestClient,
    table: RecordingTable,
    llm: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    turns: int,
    turn_number: int,
    greets: bool,
) -> None:
    """Both reuse the loaded history and keep today's values."""
    log = MagicMock(log_turn=AsyncMock())
    monkeypatch.setattr(main, "conversation_logger", log)
    monkeypatch.setattr(settings, "greeting_enabled", True)
    table.seed(turns)

    response = _chat(client, BASIC_QUESTION)

    assert response.json()["response"].endswith("Respuesta")
    assert ("asistente virtual" in response.json()["response"]) is greets
    assert log.log_turn.call_args.args[0].turn_number == turn_number
    writes = WRITES if turns > 1 else WRITES | {PROFILE}
    _assert_trips(table, {RATE}, READS, writes)


def test_iteration_limit_logs_only_stored_turns(
    client: TestClient,
    table: RecordingTable,
    llm: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """That path saves the tokens but no turn, so the log must not count one."""
    log = MagicMock(log_turn=AsyncMock())
    monkeypatch.setattr(main, "conversation_logger", log)
    monkeypatch.setattr(main, "MAX_AGENTIC_ITERATIONS", 0)
    table.seed(3)

    assert _chat(client, BASIC_QUESTION).status_code == 200
    assert log.log_turn.call_args.args[0].turn_number == 3
    _assert_trips(table, {RATE}, READS, {"update TOKENS"})


def test_rate_limited_request_costs_only_the_counter(
    client: TestClient,
    table: RecordingTable,
    llm: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "rate_limit_requests", 0)
    table.seed(19)

    response = _chat(client, BASIC_QUESTION)

    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert table.operations == [RATE]
    llm.assert_not_called()


@pytest.mark.parametrize(
    ("owner", "detail"),
    [(None, "Unknown session_id"), ("someone-else", "Forbidden session_id")],
)
def test_unauthorized_session_is_rejected_before_any_cost(
    client: TestClient,
    table: RecordingTable,
    llm: MagicMock,
    owner: Optional[str],
    detail: str,
) -> None:
    if owner is not None:
        table.seed(2, owner=owner)

    response = _chat(client, BASIC_QUESTION)

    assert (response.status_code, response.json()) == (403, {"detail": detail})
    _assert_trips(table, {RATE}, READS)
    llm.assert_not_called()


def test_first_binding_conflict_is_rejected_before_any_cost(
    client: TestClient,
    table: RecordingTable,
    llm: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table.seed(0, owner="someone-else")
    monkeypatch.setattr(main.uuid, "uuid4", lambda: SESSION_ID)

    response = _chat(client, BASIC_QUESTION, None)

    assert (response.status_code, response.json()["detail"]) == (
        403,
        "Forbidden session_id",
    )
    assert table.items[(PK, "META")]["owner"] == "someone-else"
    llm.assert_not_called()


def test_profile_is_inferred_then_recalibrated_once(
    client: TestClient, table: RecordingTable, llm: MagicMock
) -> None:
    first = _chat(client, BASIC_QUESTION, None).json()
    meta = table.items[(f"SESSION#{first['session_id']}", "META")]
    assert meta["profile"] == first["user_profile"] == "novato"

    second = _chat(client, EXPERT_QUESTION, first["session_id"]).json()
    recalibrated = second["user_profile"]
    meta = table.items[(f"SESSION#{first['session_id']}", "META")]
    assert meta["profile"] == recalibrated != "novato"
    assert meta["owner"] == PRINCIPAL

    third = _chat(client, BASIC_QUESTION, first["session_id"]).json()
    assert third["user_profile"] == recalibrated


def test_profile_is_inferred_again_after_a_failed_turn(
    client: TestClient, table: RecordingTable, llm: MagicMock
) -> None:
    """A profile is not lost for good when the LLM fails before it is saved."""
    table.seed(1, profile="novato")
    answer = llm.return_value
    llm.side_effect = LLMServiceError("down")
    assert _chat(client, EXPERT_QUESTION).status_code == 503
    assert table.items[(PK, "META")]["profile"] == "novato"

    llm.side_effect = None
    llm.return_value = answer
    profile = _chat(client, EXPERT_QUESTION).json()["user_profile"]
    assert table.items[(PK, "META")]["profile"] == profile != "novato"


@pytest.mark.parametrize("turns", [0, 1, 2, 20, 200])
def test_model_receives_the_same_history(
    client: TestClient, table: RecordingTable, llm: MagicMock, turns: int
) -> None:
    """The context is the last 20 turns, numbered and formatted as always."""
    table.seed(turns)
    expected = []
    for position, number in enumerate(range(max(0, turns - 20), turns), 1):
        lines = [
            f"Turno {position}:",
            f"Usuario: pregunta {number} ñ",
            f"Asistente: respuesta {number}",
        ]
        if number % 2:
            lines.append(f"Fuentes: raw/{number}.pdf")
        expected.append("\n".join(lines))

    assert _chat(client, BASIC_QUESTION).status_code == 200
    assert llm.call_args.kwargs["context"] == "\n\n".join(expected)


def test_turn_and_tokens_are_saved_exactly_once(
    client: TestClient, table: RecordingTable, llm: MagicMock
) -> None:
    table.seed(2)

    for count in (1, 2):
        _chat(client, BASIC_QUESTION)
        new = [t for t in table.stored_turns() if t["question"] == BASIC_QUESTION]
        assert [turn["answer"] for turn in new] == ["Respuesta"] * count
        totals = table.items[(PK, "TOKENS")]
        assert [totals[f"{kind}_tokens"] for kind in ("input", "output", "total")] == [
            7 * count,
            3 * count,
            10 * count,
        ]


@pytest.mark.parametrize("failing", ["put TURN", "update TOKENS", PROFILE])
def test_failed_write_returns_500_after_all_writes_end(
    client: TestClient, table: RecordingTable, llm: MagicMock, failing: str
) -> None:
    """No write may still be running when Lambda freezes after the response."""
    table.seed(1)
    table.failing = {failing}

    response = _chat(client, BASIC_QUESTION)

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    _assert_trips(table, {RATE}, READS, WRITES | {PROFILE})
    assert len(table.stored_turns()) == (1 if failing == "put TURN" else 2)
    assert ((PK, "TOKENS") in table.items) is (failing != "update TOKENS")


@pytest.mark.asyncio
async def test_run_parallel_waits_for_slow_calls_before_raising() -> None:
    release = threading.Event()
    finished: list[str] = []

    def fail() -> None:
        threading.Timer(0.05, release.set).start()
        raise ValueError("first")

    def slow() -> None:
        assert release.wait(timeout=5)
        finished.append("slow")

    with pytest.raises(ValueError, match="first"):
        await run_parallel(fail, slow)
    assert finished == ["slow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_stale", [False, True])
async def test_buffered_turn_keeps_sequential_fenced_writes(
    table: RecordingTable, llm: MagicMock, is_stale: bool
) -> None:
    """Fenced writes check one lease item: in parallel they would conflict."""
    table.seed(2)
    lease_token = "successor" if is_stale else "owner"
    table.items[(PK, "BUFFER")] = {
        "PK": PK,
        "SK": "BUFFER",
        "lease_token": lease_token,
    }
    turn = main._process_chat_message(
        session_id=SESSION_ID,
        message=BASIC_QUESTION,
        llm_client=main.llm_client,
        s3_client=main.s3_client,
        file_inputs_client=main.file_inputs_client,
        processing_generation="generation-1",
        processing_token="owner",
    )

    if is_stale:
        with pytest.raises(StaleProcessingOwnershipError):
            await turn
        assert table.operations[2:] == ["transact Put"]
        assert len(table.stored_turns()) == 2
        return
    await turn
    assert table.operations[2:] == ["transact Put", "transact Update"]
    assert (PK, "TURN#generation-1") in table.items


def test_memory_mode_keeps_its_behaviour(
    client: TestClient, llm: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = MagicMock(log_turn=AsyncMock())
    monkeypatch.setattr(main, "conversation_logger", log)

    first = _chat(client, BASIC_QUESTION, None).json()
    session_id = first["session_id"]
    assert session_manager.get_user_profile(session_id) == "novato"
    assert _chat(client, EXPERT_QUESTION, session_id).status_code == 200

    assert llm.call_args.kwargs["context"] == (
        f"Turno 1:\nUsuario: {BASIC_QUESTION}\nAsistente: Respuesta"
    )
    assert len(session_manager.get_history(session_id)) == 2
    assert session_manager.get_user_profile(session_id) != "novato"
    assert session_manager.get_token_totals(session_id).total_tokens == 20
    numbers = [call.args[0].turn_number for call in log.log_turn.call_args_list]
    assert numbers == [1, 2]
    assert _chat(client, "Hola", "never-issued").json() == {
        "detail": "Unknown session_id"
    }


def test_wire_requests_are_encoded_once() -> None:
    """Check the real request bodies: the fake table cannot see encoding errors."""
    resource = boto3.resource(
        "dynamodb",
        region_name="us-east-1",
        aws_access_key_id="x",
        aws_secret_access_key="x",
    ).Table("wire-table")
    sent: list[dict[str, Any]] = []

    def respond(request: Any, **_: Any) -> AWSResponse:
        sent.append(json.loads(request.body))
        raw = SimpleNamespace(stream=lambda: iter([b"{}"]))
        return AWSResponse(request.url, 200, {}, raw)

    resource.meta.client.meta.events.register("before-send.dynamodb", respond)
    repository = DynamoDBStateRepository(table=resource)
    session_manager.set_state_repository(repository)

    session_manager.add_turn("s", "¿Qué?", "Así", ["a.pdf"])
    repository.add_token_usage(
        "s", TokenTotals(input_tokens=1, output_tokens=2, total_tokens=3)
    )
    repository.set_user_profile("s", "experto")
    repository.get_session_metadata("s")
    repository.get_turns("s", 20)

    put, tokens, profile, get, query = sent
    assert {body["TableName"] for body in sent} == {"wire-table"}
    assert put["Item"].pop("SK")["S"].startswith("TURN#")
    assert set(put["Item"].pop("timestamp")) == {"S"}
    assert set(put["Item"].pop("expires_at")) == {"N"}
    assert put["Item"] == {
        "PK": {"S": "SESSION#s"},
        "question": {"S": "¿Qué?"},
        "answer": {"S": "Así"},
        "source_documents": {"L": [{"S": "a.pdf"}]},
    }
    assert tokens["Key"] == {"PK": {"S": "SESSION#s"}, "SK": {"S": "TOKENS"}}
    values = tokens["ExpressionAttributeValues"]
    assert set(values.pop(":ttl")) == {"N"}
    assert values == {":input": {"N": "1"}, ":output": {"N": "2"}, ":total": {"N": "3"}}
    assert profile["ExpressionAttributeValues"][":profile"] == {"S": "experto"}
    assert get["Key"] == {"PK": {"S": "SESSION#s"}, "SK": {"S": "META"}}
    assert query["ExpressionAttributeValues"] == {
        ":pk": {"S": "SESSION#s"},
        ":prefix": {"S": "TURN#"},
    }
