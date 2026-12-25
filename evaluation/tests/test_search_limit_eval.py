"""Tests for the search limit questions and comparison."""

from typing import Any

from evaluation.search_limit_eval import build_questions, compare


def _catalog(count: int) -> dict[str, Any]:
    return {
        "productos": [
            {
                "nombre_comercial": f"Panel {i}",
                "fabricante": "Jinko" if i < 10 else "Trina",
                "categoria": "paneles",
                "variantes": [
                    {"modelo": f"P{i}", "parametros_clave": {"potencia_w": 400 + i}}
                ],
            }
            for i in range(count)
        ]
    }


def test_questions_target_products_left_out_by_the_limit() -> None:
    """Brand, model and capacity questions point past the first products."""
    questions = {q["kind"]: q for q in build_questions(_catalog(12), 10)}

    assert questions["marca"]["expect_any"] == ["Trina"]
    assert questions["modelo"]["expect_any"] == ["Panel 11"]
    assert questions["capacidad"]["query"] == "¿Tienen paneles de 410 W?"
    assert questions["capacidad"]["expect_any"] == ["Panel 10"]
    assert questions["amplia"]["expect_any"] == []
    assert "inexistente" in questions


def test_categories_that_fit_are_skipped() -> None:
    """The limit changes nothing there, so only the comparison remains."""
    kinds = [q["kind"] for q in build_questions(_catalog(10), 10)]

    assert kinds == ["comparación"]


def test_compare_counts_a_question_that_passes_less_often() -> None:
    """A denial or an error with the limit on is a regression."""
    questions = [
        {"id": "a", "query": "¿Trina?", "expect_any": ["Trina"]},
        {"id": "b", "query": "¿Qué hay?", "expect_any": []},
    ]
    good = {"response": "Sí, hay TRINA", "error": ""}
    denial = {"response": "No manejamos esa marca", "error": ""}
    failed = {"response": "", "error": "HTTP 503"}

    text, regressions = compare(
        questions,
        {"a": [good, good], "b": [failed]},
        {"a": [good, denial], "b": [good]},
    )

    assert regressions == 1
    assert "| a | 2/2 | 1/2 | EMPEORA |" in text
    assert "| b | 0/1 | 1/1 | leer a mano |" in text
    assert "No manejamos esa marca" in text
