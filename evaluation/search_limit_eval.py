"""Questions and comparison for the `buscar_producto` limit.

See docs/evaluation-search-limit.md. `build` writes a harness dataset aimed at
products that the limit leaves out of a broad search; `compare` contrasts the
harness reports obtained with the limit off and on. Neither calls the LLM.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

CATEGORIES = {
    "paneles": ("paneles", "potencia_w", "W"),
    "inversores": ("inversores", "capacidad", "W"),
    "controladores": ("controladores", "capacidad_a", "A"),
    "baterias": ("baterías", "capacidad", ""),
}
ABSENT_MANUFACTURER = "Zyntrava"


def build_questions(catalog: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    """Build questions whose answers are outside the first `limit` products.

    Args:
        catalog: Parsed catalog_index.json.
        limit: Products per search that the limit will allow.

    Returns:
        Harness queries. `expect_any` holds texts of which the answer must
        contain at least one; without it the answer needs a human reading.
    """
    questions: list[dict[str, Any]] = []

    def add(kind: str, query: str, expect_any: list[str] | None = None) -> None:
        questions.append(
            {
                "id": f"sl{len(questions) + 1:03d}-{kind}",
                "query": query,
                "expected_intent": "product_info",
                "should_escalate": False,
                "kind": kind,
                "expect_any": expect_any or [],
            }
        )

    for category, (label, field, unit) in CATEGORIES.items():
        products = [
            p for p in catalog["productos"] if p["categoria"].lower() == category
        ]
        if len(products) <= limit:
            continue
        shown, hidden = products[:limit], products[limit:]
        add("amplia", f"¿Qué {label} manejan?")

        visible = {p["fabricante"] for p in shown}
        brands = [p["fabricante"] for p in hidden if p["fabricante"] not in visible]
        if brands:
            add("marca", f"¿Tienen {label} de la marca {brands[-1]}?", [brands[-1]])

        last = hidden[-1]
        add(
            "modelo",
            f"¿Manejan {label} {last['nombre_comercial']}?",
            [last["nombre_comercial"]],
        )

        def capacities(items: list[dict[str, Any]]) -> dict[Any, list[str]]:
            found: dict[Any, list[str]] = {}
            for item in items:
                for variant in item["variantes"]:
                    if (value := variant["parametros_clave"].get(field)) is not None:
                        found.setdefault(value, []).append(item["nombre_comercial"])
            return found

        seen = capacities(shown)
        rare = {k: v for k, v in capacities(hidden).items() if k not in seen}
        if rare and unit:
            value = min(rare, key=lambda k: (len(rare[k]), str(k)))
            add("capacidad", f"¿Tienen {label} de {value} {unit}?", rare[value])

        add("inexistente", f"¿Tienen {label} de la marca {ABSENT_MANUFACTURER}?")

    add(
        "comparación",
        "Busca qué paneles, inversores, controladores y baterías manejan y dame "
        "un resumen de cada categoría",
    )
    return questions


def load_answers(report_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Group the result rows of every JSON report in a directory by query."""
    answers: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(report_dir.rglob("*.json")):
        report = json.loads(path.read_text(encoding="utf-8"))
        for row in report.get("results", []):
            answers.setdefault(row["query_id"], []).append(row)
    if not answers:
        raise SystemExit(f"No harness reports in {report_dir}")
    return answers


def passed(row: dict[str, Any], expect_any: list[str]) -> bool:
    """Return whether an answer arrived and contains an expected text."""
    text = str(row.get("response", "")).casefold()
    return not row.get("error") and (
        not expect_any or any(item.casefold() in text for item in expect_any)
    )


def compare(
    questions: list[dict[str, Any]],
    off: dict[str, list[dict[str, Any]]],
    on: dict[str, list[dict[str, Any]]],
) -> tuple[str, int]:
    """Compare both runs question by question.

    Args:
        questions: Dataset written by `build`.
        off: Answers with the limit disabled, by query id.
        on: Answers with the limit enabled, by query id.

    Returns:
        A Markdown report with every answer, and the number of regressions:
        questions that pass less often with the limit on.
    """
    regressions = 0
    table = ["| Pregunta | Sin límite | Con límite | |", "|---|---|---|---|"]
    details = []
    for question in questions:
        key, expected = question["id"], question["expect_any"]
        rates, cells = [], []
        for name, answers in (("Sin límite", off), ("Con límite", on)):
            rows = answers.get(key, [])
            good = sum(passed(row, expected) for row in rows)
            rates.append(good / len(rows) if rows else 0.0)
            cells.append(f"{good}/{len(rows)}")
            details.append(f"\n### {key} · {name}\n\n> {question['query']}")
            details += [f"\n{row.get('error') or row['response']}" for row in rows]
        worse = rates[1] < rates[0] or not on.get(key)
        regressions += worse
        note = "EMPEORA" if worse else "" if expected else "leer a mano"
        table.append(f"| {key} | {cells[0]} | {cells[1]} | {note} |")
    return "\n".join([*table, *details]) + "\n", regressions


def main() -> int:
    """Run the `build` or `compare` command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--catalog", type=Path, required=True)
    build.add_argument("--dataset", type=Path, required=True)
    build.add_argument("--limit", type=int, default=10)
    contrast = commands.add_parser("compare")
    contrast.add_argument("--dataset", type=Path, required=True)
    contrast.add_argument("--off", type=Path, required=True)
    contrast.add_argument("--on", type=Path, required=True)
    contrast.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "build":
        catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
        questions = build_questions(catalog, args.limit)
        args.dataset.write_text(
            json.dumps(questions, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"{len(questions)} preguntas en {args.dataset}")
        return 0

    text, regressions = compare(
        json.loads(args.dataset.read_text(encoding="utf-8")),
        load_answers(args.off),
        load_answers(args.on),
    )
    args.report.write_text(text, encoding="utf-8")
    print(text.split("\n\n###")[0])
    print(f"\nEmpeoran: {regressions}. Respuestas completas en {args.report}")
    return 1 if regressions else 0


if __name__ == "__main__":
    sys.exit(main())
