"""Tests for the limit on `buscar_producto` results."""

import json
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.app.catalog import Catalog, CatalogProduct
from backend.app.config import Settings, settings
from backend.app.search_results import SearchFilters, format_search_results
from backend.main import _handle_buscar_producto_tool, _process_buscar_producto


def product(
    name: str,
    capacities: List[Any],
    fabricante: str = "Must",
    tipo: str = "multifuncional",
    models: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build an inverter entry with one variant per capacity."""
    models = models or [f"{name}-{capacity}" for capacity in capacities]
    return {
        "nombre_comercial": name,
        "fabricante": fabricante,
        "categoria": "inversores",
        "descripcion": f"Inversor {name}",
        "ruta_s3": f"raw/inversores/{name}.pdf",
        "parametros_comunes": {"tipo": tipo},
        "variantes": [
            {"modelo": model, "parametros_clave": {"capacidad": capacity}}
            for model, capacity in zip(models, capacities)
        ],
    }


def unlimited_output(results: List[CatalogProduct], categoria: str) -> str:
    """Reference copy of the output before the limit existed."""
    lines = [
        f"Se encontraron {len(results)} producto(s) en la categoría '{categoria}':\n"
    ]
    for item in results:
        lines.append(f"\n## {item.nombre_comercial} ({item.fabricante})")
        if item.descripcion:
            lines.append(f"Descripción: {item.descripcion}")
        lines.append("Modelos disponibles:")
        for variant in item.variantes:
            params = ", ".join(f"{k}: {v}" for k, v in variant.parametros_clave.items())
            lines.append(f"  - {variant.modelo or 'Sin nombre'} ({params})")
        lines.append(
            "  → Para ver más detalles, usa leer_ficha_tecnica con ruta_s3: "
            f"{item.ruta_s3}"
        )
    return "\n".join(lines)


def run(
    products: List[Dict[str, Any]],
    max_products: int = 10,
    max_variants: int = 10,
    **filters: Any,
) -> str:
    """Search a catalog and format the results like the tool does."""
    results = Catalog({"productos": products}).search(categoria="inversores", **filters)
    return format_search_results(
        results,
        SearchFilters(categoria="inversores", **filters),
        max_products=max_products,
        max_variants=max_variants,
    )


def names(output: str) -> List[str]:
    """Return the listed product names, in order."""
    return [
        line[3:].rsplit(" (", 1)[0]
        for line in output.splitlines()
        if line.startswith("## ")
    ]


def models(output: str) -> List[str]:
    """Return the listed variant models, in order."""
    return [
        line[4:].rsplit(" (", 1)[0]
        for line in output.splitlines()
        if line.startswith("  - ") and not line.startswith("  - (")
    ]


ALL_FILTERS: List[Dict[str, Any]] = [
    {},
    {"fabricante": "must"},
    {"capacidad_min": 3000},
    {"capacidad_max": 3000},
    {"capacidad_min": 2000, "capacidad_max": 3000},
    {"tipo": "multifuncional"},
    {"modelo_contiene": "p1"},
    {
        "fabricante": "must",
        "capacidad_min": 1000,
        "capacidad_max": 5000,
        "tipo": "multifuncional",
        "modelo_contiene": "p",
    },
]


@pytest.mark.parametrize("filters", ALL_FILTERS)
@pytest.mark.parametrize("limits", [(10, 10), (0, 0)])
def test_output_is_identical_when_everything_fits_or_limit_is_disabled(
    filters: Dict[str, Any], limits: tuple[int, int]
) -> None:
    """At exactly the limit, or with 0, the text is byte-identical to before."""
    size = 10 if limits[0] else 60
    products = [
        product(f"P{i}", [1000 * (v + 1) for v in range(size)]) for i in range(size)
    ]
    products[3]["variantes"][0]["modelo"] = ""
    products[4]["descripcion"] = None
    results = Catalog({"productos": products}).search(categoria="inversores", **filters)
    assert results

    output = run(products, *limits, **filters)

    assert output.encode() == unlimited_output(results, "inversores").encode()


@pytest.mark.parametrize("filters", ALL_FILTERS)
def test_every_filter_reports_totals_and_never_exceeds_the_limit(
    filters: Dict[str, Any],
) -> None:
    """Totals count every match, also the ones left out."""
    products = [product(f"P1{i}", [1000, 2000, 3000]) for i in range(37)]

    output = run(products, **filters)

    assert len(names(output)) == 10
    assert "Se encontraron 37 producto(s)" in output
    assert "Aquí se listan solo 10" in output
    assert "otros 27 producto(s) también coinciden" in output
    assert "NO significa que no exista" in output
    for refinement in ("fabricante", "capacidad_min", "tipo", "modelo_contiene"):
        assert refinement in output
    assert output == run(products, **filters)


def test_summary_names_manufacturers_capacities_and_types_left_out() -> None:
    """The cut text describes every match, not only the listed ones."""
    products = [product(f"P{i}", [1000]) for i in range(10)]
    products += [
        product("Tail", [9000], fabricante="Victron", tipo="hibrido"),
        product("Bad", ["n/a"], fabricante="Victron"),
    ]

    output = run(products)

    assert "Tail" not in output
    assert "- Fabricantes: Must (10), Victron (2)" in output
    assert "- Capacidad: capacidad de 1000 a 9000" in output
    assert "- Tipos: multifuncional (11), hibrido (1)" in output


def test_summary_lists_are_bounded() -> None:
    """A catalog with many manufacturers cannot grow the summary without limit."""
    products = [product(f"P{i}", [1000], fabricante=f"F{i:02}") for i in range(50)]

    assert "F19 (1) y 30 más" in run(products)


def test_unfiltered_cut_keeps_catalog_order() -> None:
    """Without filters there is no relevance, so the catalog decides."""
    products = [product(f"P{i}", [1000]) for i in range(12)]

    output = run(products)

    assert names(output) == [f"P{i}" for i in range(10)]
    assert "por: orden del catálogo." in output


@pytest.mark.parametrize(
    ("bounds", "weaker"),
    [
        ({"capacidad_min": 2700, "capacidad_max": 3300}, 2700),
        ({"capacidad_min": 3000}, 3500),
        ({"capacidad_max": 3000}, 1000),
        ({"capacidad_min": 0, "capacidad_max": 3000}, 1000),
        ({"capacidad_min": 3000, "capacidad_max": 999999}, 500000),
    ],
)
def test_requested_capacity_survives_the_cut(
    bounds: Dict[str, float], weaker: int
) -> None:
    """The product at the requested capacity goes first, even if it is last."""
    products = [product(f"P{i}", [weaker]) for i in range(20)]
    products.append(product("Exact", [3000]))

    output = run(products, **bounds)

    assert names(output) == ["Exact", *[f"P{i}" for i in range(9)]]
    assert "capacidad más cercana a 3000" in output


def test_requested_model_survives_the_cut() -> None:
    """Exact text goes first, then whole numbers or words, then fragments."""
    products = [product(f"Partial{i}", [1], models=["PC13000"]) for i in range(20)]
    products.append(product("Whole", [1], models=["PC 3000W"]))
    products.append(product("Exact", [1], models=["3000"]))

    output = run(products, modelo_contiene="3000")

    assert names(output)[:3] == ["Exact", "Whole", "Partial0"]
    assert "modelo más parecido a '3000'" in output


def test_model_and_capacity_outrank_manufacturer() -> None:
    """An exact manufacturer cannot displace a closer capacity."""
    products = [product(f"Far{i}", [3500], fabricante="Must") for i in range(10)]
    products.append(product("Other", [3500], fabricante="Mustang"))
    products.append(product("Near", [3000], fabricante="Mustang"))

    listed = names(run(products, fabricante="Must", capacidad_min=3000))

    assert listed == ["Near", *[f"Far{i}" for i in range(9)]]


def test_ranking_ignores_variants_that_fail_a_filter() -> None:
    """The exact capacity in a variant of another type earns nothing."""
    products = [product(f"P{i}", [3200]) for i in range(10)]
    products.append(product("Mixed", [3000, 5000]))
    products[-1]["variantes"][0]["parametros_clave"]["tipo"] = "hibrido"

    output = run(products, capacidad_min=3000, tipo="multifuncional")

    assert "Se encontraron 11 producto(s)" in output
    assert "Mixed" not in output


@pytest.mark.parametrize("bound", [float("nan"), float("inf")])
def test_non_finite_bounds_do_not_break_the_order(bound: float) -> None:
    """JSON accepts NaN and Infinity; ranking ignores them."""
    products = [product(f"P{i}", [1000 + i]) for i in range(12)]

    assert names(run(products, capacidad_max=bound))[0] == "P0"


def test_variants_are_bounded_with_matching_ones_first() -> None:
    """The variant asked for is listed even when it is the last of many."""
    products = [product("Big", [1000 * (i + 1) for i in range(30)])]

    output = run(products, capacidad_min=30000, capacidad_max=30000)

    assert output.startswith("Se encontraron 1 producto(s) en la categoría")
    assert models(output) == ["Big-30000", *[f"Big-{n}000" for n in range(1, 10)]]
    assert "tiene 30 modelos y aquí se listan 10" in output
    assert "De los no listados, 0 cumplen los filtros" in output
    assert "capacidad de 1000 a 30000" in output


def test_variant_note_counts_hidden_matches() -> None:
    """Matching variants that do not fit are counted, not hidden silently."""
    products = [product("Big", [1000 * (i + 1) for i in range(30)])]

    output = run(products, capacidad_min=16000)

    assert models(output) == [f"Big-{n}000" for n in range(16, 26)]
    assert "De los no listados, 5 cumplen los filtros" in output


@pytest.mark.parametrize(
    ("limits", "product_count", "variant_count"),
    [((0, 10), 15, 150), ((10, 0), 10, 200), ((0, 0), 15, 300)],
)
def test_each_limit_is_disabled_on_its_own(
    limits: tuple[int, int], product_count: int, variant_count: int
) -> None:
    """0 lifts one limit and leaves the other in place."""
    products = [product(f"P{i}", list(range(1, 21))) for i in range(15)]

    output = run(products, *limits)

    assert len(names(output)) == product_count
    assert len(models(output)) == variant_count


def test_both_handlers_read_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment turns the limit on and off in the tool handlers."""
    catalog = Catalog({"productos": [product(f"P{i}", [1000]) for i in range(15)]})
    arguments = {"categoria": "inversores"}
    call = {"function": {"arguments": json.dumps(arguments)}}
    expected = unlimited_output(catalog.products, "inversores")

    with (
        patch("backend.main.get_catalog", return_value=catalog),
        patch("backend.main.get_catalog_search", return_value=catalog),
    ):
        try:
            for value, count in (("3", 3), ("0", 15)):
                monkeypatch.setenv("SEARCH_MAX_PRODUCTS", value)
                settings.reset()
                output = _process_buscar_producto(arguments, "session")
                assert len(names(output)) == count
                assert _handle_buscar_producto_tool(call) == (output, False)
            assert output == expected
        finally:
            settings.reset()


def test_catalog_search_itself_is_not_limited() -> None:
    """`leer_ficha_tecnica` takes the first match of the unranked, full list."""
    products = [product(f"P{i}", [5000 - i]) for i in range(40)]

    results = Catalog({"productos": products}).search(
        categoria="inversores", capacidad_min=1
    )

    assert [p.nombre_comercial for p in results] == [f"P{i}" for i in range(40)]


def test_settings_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both limits default to 10 and reject negative values."""
    for name in ("SEARCH_MAX_PRODUCTS", "SEARCH_MAX_VARIANTS_PER_PRODUCT"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.search_max_products == 10
    assert defaults.search_max_variants_per_product == 10
    with pytest.raises(ValidationError):
        Settings(_env_file=None, search_max_products=-1)
