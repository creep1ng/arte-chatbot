"""Text patterns run on the event loop: linear time, and unchanged results."""

import json
import logging
import random
import re
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.app import conversation_logger, user_profiler, whatsapp_formatter
from backend.app import llm_client as llm_client_module
from backend.app.auth import verify_api_key
from backend.app.conversation_logger import redact_text
from backend.app.llm_client import LLMClient
from backend.app.user_profiler import infer_user_profile
from backend.app.whatsapp_formatter import format_for_whatsapp
from backend.main import _extract_intent_type, app
from backend.tests.conftest import make_llm_response

# The patterns these replaced: slower, but they define the expected results.
OLD_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
OLD_LINKS = re.compile(r"\[([^\]]+)\]\([^)]+\)")
OLD_SEARCHES = {
    r"\d\s*°?[cC]\b": r"\d+\s*°?[cC]\b",
    r"\d\.\d": r"\d+\.\d+",
}

DATASET = Path(__file__).parents[2] / "evaluation" / "dataset.json"
QUESTIONS = [case["query"] for case in json.loads(DATASET.read_text("utf-8"))]
SENSITIVE = {
    "Mi email: user@example.com, token=abc123": "Mi email: [REDACTED], [REDACTED]",
    "La clave sk-testsecret123456 no debe verse": "La clave [REDACTED] no debe verse",
    "Llámame al +57 300 123 4567, gracias": "Llámame al +[REDACTED], gracias",
    "password: hunter2": "[REDACTED]",
    # Addresses glued together: a plain lookbehind would leave the second one.
    "ana@x.com-luis@y.com": "[REDACTED][REDACTED]",
    "a@b.co%c@d.com+e@f.org fin": "[REDACTED][REDACTED][REDACTED] fin",
    # What precedes the first word boundary of a run is not part of the address.
    "...ana@x.com": "...[REDACTED]",
    "ñab.c@x.com": "ñab[REDACTED]",
    "ñana@x.com": "ñana@x.com",
}


def _old_redact(text: str) -> str:
    """Redact as before the change."""
    text = OLD_EMAIL.sub("[REDACTED]", text)
    for pattern in conversation_logger._REDACTION_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _random_texts(alphabet: str, count: int, max_length: int) -> list[str]:
    """Return a reproducible corpus of random strings."""
    rng = random.Random(20261224)
    return [
        "".join(rng.choices(alphabet, k=rng.randint(1, max_length)))
        for _ in range(count)
    ]


def _cpu_seconds(function: Callable[[str], object], text: str) -> float:
    """Return the best CPU time of this thread over several calls."""
    best = float("inf")
    for _ in range(5):
        start = time.thread_time()
        function(text)
        best = min(best, time.thread_time() - start)
    return best


def _infer(text: str) -> str:
    """Infer the profile of a first message."""
    return infer_user_profile([], text)


@pytest.mark.parametrize(
    ("function", "unit"),
    [
        (_infer, "1"),
        (_infer, "1 "),
        (_infer, "1" + " " * 50),
        (redact_text, "a."),
        (redact_text, "a-"),
        (redact_text, "ñaaaaaaa."),
        (redact_text, "a@b."),
        (redact_text, "a@x.co-"),
        (redact_text, "1 "),
        (format_for_whatsapp, "["),
        (format_for_whatsapp, "[a]("),
        (format_for_whatsapp, "[a]()"),
        (_extract_intent_type, "[INTENT: a"),
        (_extract_intent_type, "[CONFIDENCE: 1"),
    ],
)
def test_cpu_grows_linearly(function: Callable[[str], object], unit: str) -> None:
    """8x the text costs about 8x the CPU; a quadratic pattern costs up to 64x."""
    small, large = ((unit * size)[:size] for size in (2_000, 16_000))

    ratio = _cpu_seconds(function, large) / _cpu_seconds(function, small)

    assert ratio < 24, f"8x the text took {ratio:.0f}x the CPU"


@pytest.mark.parametrize(("text", "expected"), SENSITIVE.items())
def test_redacts_known_examples(text: str, expected: str) -> None:
    """Every known example gives the exact text the old pattern gave."""
    assert redact_text(text) == expected == _old_redact(text)


def test_redaction_matches_old_pattern() -> None:
    """Redaction is identical on random strings, long runs and real questions."""
    texts = _random_texts("ab.-@_ ñ1", 40_000, 18)
    texts += _random_texts("ab@.co-%+", 10_000, 60)
    texts += [f"{question} {email}" for question in QUESTIONS for email in SENSITIVE]

    assert [t for t in texts if redact_text(t) != _old_redact(t)] == []


def test_profile_matches_old_patterns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scores are identical on random strings and real questions."""
    texts = _random_texts("12 .°cCx\n", 40_000, 14)
    texts += QUESTIONS + [f"{question} 25.5 °C" for question in QUESTIONS]
    new = [user_profiler._extract_specificity_score(text) for text in texts]

    used = set()

    def old_search(pattern: str, text: str) -> re.Match[str] | None:
        used.add(pattern)
        return re.search(OLD_SEARCHES.get(pattern, pattern), text)

    monkeypatch.setattr(user_profiler, "re", MagicMock(search=old_search))
    old = [user_profiler._extract_specificity_score(text) for text in texts]

    assert OLD_SEARCHES.keys() <= used
    assert new == old


def test_links_match_old_pattern() -> None:
    """Links are stripped as before, also when they are malformed."""
    texts = _random_texts("[]()a\n", 60_000, 16) + QUESTIONS

    strip = whatsapp_formatter._strip_link_urls
    assert [t for t in texts if strip(t) != OLD_LINKS.sub(r"\1", t)] == []


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_chat_redacts_previews_only_for_debug(
    level: int, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/chat builds redacted previews only when DEBUG logs are written."""
    monkeypatch.setattr(app, "dependency_overrides", {verify_api_key: lambda: "k"})
    caplog.set_level(level, logger="backend.main")
    llm = "backend.main.llm_client.get_llm_response_with_tools"

    with (
        patch(llm, return_value=make_llm_response(text="[INTENT: FAQ] Hola")),
        patch("backend.main.redact_text", wraps=redact_text) as redact,
    ):
        response = TestClient(app).post(
            "/chat", json={"message": "Soy ana@x.com", "is_final": True}
        )

    assert response.status_code == 200
    session_id = response.json()["session_id"]
    previews = [m for m in caplog.messages if "[REDACTED]" in m]
    if level == logging.INFO:
        assert redact.call_count == 0
        assert previews == []
    else:
        assert previews[0].startswith("Incoming request: request_id=")
        assert previews[0].endswith(
            f", session_id={session_id}, message_preview=Soy [REDACTED]"
        )
        assert previews[1:] == [
            "Query expandida: original='Soy [REDACTED]', "
            f"expandida='Soy [REDACTED]', session_id={session_id}"
        ]
    assert "ana@x.com" not in caplog.text


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_llm_client_redacts_preview_only_for_debug(
    level: int, caplog: pytest.LogCaptureFixture
) -> None:
    """The LLM client builds its redacted preview only when DEBUG is on."""
    caplog.set_level(level, logger=llm_client_module.__name__)

    with (
        patch.object(llm_client_module, "OpenAI") as openai,
        patch.object(llm_client_module, "redact_text", wraps=redact_text) as redact,
    ):
        openai.return_value.responses.create.return_value = MagicMock(
            output_text="Hola", output=[]
        )
        LLMClient(api_key="sk-test-key", model="m").get_llm_response_with_tools(
            message="Soy ana@x.com", session_id="s1"
        )

    previews = [m for m in caplog.messages if m.startswith("LLM call with tools")]
    if level == logging.INFO:
        assert redact.call_count == 0
        assert previews == []
    else:
        tools = len(llm_client_module.get_tool_definitions())
        assert previews == [
            "LLM call with tools: model=m, session_id=s1, "
            f"message_preview=Soy [REDACTED], num_tools={tools}"
        ]
