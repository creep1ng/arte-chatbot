"""Text that the `buscar_producto` tool returns to the LLM.

Everything is listed, in catalog order, while it fits under the configured
limits. Only when something has to be cut are products or variants ranked, and
the text then states how many matched, how many are shown and how to refine.
"""

import re
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

from backend.app.catalog import (
    CAPACITY_FIELD_BY_CATEGORY,
    TYPE_FIELD_BY_CATEGORY,
    Catalog,
    CatalogProduct,
    ProductVariant,
    normalize_numeric,
)

# Distinct manufacturers or types named in the summary of a cut search.
MAX_SUMMARY_VALUES = 20

# (text match, distance to the requested capacity); lower is better.
VariantRank = Tuple[int, float]


@dataclass(frozen=True)
class SearchFilters:
    """Filters of one `buscar_producto` call."""

    categoria: str
    fabricante: Optional[str] = None
    capacidad_min: Optional[float] = None
    capacidad_max: Optional[float] = None
    tipo: Optional[str] = None
    modelo_contiene: Optional[str] = None

    @property
    def has_variant_filters(self) -> bool:
        """Return whether any filter applies to individual variants."""
        return bool(
            self.modelo_contiene
            or self.tipo
            or self.capacidad_min is not None
            or self.capacidad_max is not None
        )

    @property
    def target_capacity(self) -> Optional[float]:
        """Return the capacity that results are ranked by closeness to.

        A narrow range (maximum up to twice the minimum) is read as an
        approximate value, so its midpoint is used. A wide or open range starts
        at its minimum, and a range with only a maximum starts at that maximum.
        """
        minimum = normalize_numeric(self.capacidad_min)
        maximum = normalize_numeric(self.capacidad_max)
        if minimum is None or minimum <= 0:
            return maximum if maximum is not None else minimum
        if maximum is not None and minimum <= maximum <= 2 * minimum:
            return (minimum + maximum) / 2
        return minimum


def format_search_results(
    results: List[CatalogProduct],
    filters: SearchFilters,
    max_products: int,
    max_variants: int,
) -> str:
    """Format search results for the LLM within the configured limits.

    Args:
        results: Every matching product, in catalog order.
        filters: Filters that produced the results.
        max_products: Maximum products listed; 0 lists all of them.
        max_variants: Maximum variants listed per product; 0 lists all of them.

    Returns:
        The tool output text.
    """
    if max_products and len(results) > max_products:
        shown = _rank_products(results, filters)[:max_products]
        lines = _cut_header(results, len(shown), filters)
    else:
        shown = results
        lines = [
            f"Se encontraron {len(results)} producto(s) en la categoría "
            f"'{filters.categoria}':\n"
        ]

    for product in shown:
        lines.append(f"\n## {product.nombre_comercial} ({product.fabricante})")
        if product.descripcion:
            lines.append(f"Descripción: {product.descripcion}")
        lines.append("Modelos disponibles:")
        lines.extend(_variant_lines(product, filters, max_variants))
        lines.append(
            "  → Para ver más detalles, usa leer_ficha_tecnica con ruta_s3: "
            f"{product.ruta_s3}"
        )

    return "\n".join(lines)


def _text_match_rank(requested: Optional[str], value: str) -> int:
    """Rank how well a value contains the requested text.

    Args:
        requested: Text the user asked for, if any.
        value: Catalog text that already contains it.

    Returns:
        0 for the exact text (or nothing requested), 1 when it appears whole and
        2 when it only appears inside a longer number or word, as "500" in "1500".
    """
    needle = (requested or "").strip().casefold()
    text = value.strip().casefold()
    if not needle or needle == text:
        return 0

    def same_kind(character: str) -> str:
        if character.isdigit():
            return r"\d"
        return r"[^\W\d_]" if character.isalpha() else r"(?!)"

    whole = f"(?<!{same_kind(needle[0])}){re.escape(needle)}(?!{same_kind(needle[-1])})"
    return 1 if re.search(whole, text) else 2


def _matching_variants(
    product: CatalogProduct, filters: SearchFilters
) -> List[ProductVariant]:
    """Return the variants of a product that satisfy the filters."""
    return Catalog.matching_variants(
        product,
        capacidad_min=filters.capacidad_min,
        capacidad_max=filters.capacidad_max,
        tipo=filters.tipo,
        modelo_contiene=filters.modelo_contiene,
    )


def _capacity(product: CatalogProduct, variant: ProductVariant) -> Optional[float]:
    """Return the capacity of a variant in its category's documented field."""
    field = CAPACITY_FIELD_BY_CATEGORY.get(product.categoria.lower())
    return normalize_numeric(variant.parametros_clave.get(field)) if field else None


def _variant_rank(
    product: CatalogProduct, variant: ProductVariant, filters: SearchFilters
) -> VariantRank:
    """Rank a matching variant by model text, then by closeness in capacity."""
    target = filters.target_capacity
    distance = 0.0
    if target is not None:
        capacity = _capacity(product, variant)
        distance = float("inf") if capacity is None else abs(capacity - target)
    return _text_match_rank(filters.modelo_contiene, variant.modelo), distance


def _rank_products(
    results: List[CatalogProduct], filters: SearchFilters
) -> List[CatalogProduct]:
    """Sort products by their best variant, then manufacturer, then catalog order."""
    if not filters.has_variant_filters and not filters.fabricante:
        return results

    def rank(product: CatalogProduct) -> Tuple[VariantRank, int]:
        best = min(
            (
                _variant_rank(product, variant, filters)
                for variant in _matching_variants(product, filters)
            ),
            default=(0, 0.0),
        )
        return best, _text_match_rank(filters.fabricante, product.fabricante)

    return sorted(results, key=rank)


def _variant_lines(
    product: CatalogProduct, filters: SearchFilters, max_variants: int
) -> List[str]:
    """List the variants of a product, matching ones first when some are cut."""
    variants = product.variantes
    hidden_note: List[str] = []

    if max_variants and len(variants) > max_variants:
        matching = _matching_variants(product, filters)
        matching_ids = {id(variant) for variant in matching}
        others = [v for v in variants if id(v) not in matching_ids]
        matching.sort(key=lambda v: _variant_rank(product, v, filters))
        hidden_matching = max(0, len(matching) - max_variants)
        note = (
            f"  - (Este producto tiene {len(variants)} modelos y aquí se listan "
            f"{max_variants}."
        )
        if filters.has_variant_filters:
            note += f" De los no listados, {hidden_matching} cumplen los filtros."
        capacities = _capacity_range(product.categoria, variants)
        if capacities:
            note += f" Entre todos: {capacities}."
        hidden_note = [
            note + " Para ver los demás, busca con modelo_contiene o "
            "capacidad_min/capacidad_max.)"
        ]
        variants = (matching + others)[:max_variants]

    lines = []
    for variant in variants:
        params = ", ".join(f"{k}: {v}" for k, v in variant.parametros_clave.items())
        lines.append(f"  - {variant.modelo or 'Sin nombre'} ({params})")
    return lines + hidden_note


def _capacity_range(
    categoria: str, variants: Iterable[ProductVariant]
) -> Optional[str]:
    """Describe the capacity range of some variants, if they declare any."""
    field = CAPACITY_FIELD_BY_CATEGORY.get(categoria.lower())
    if field is None:
        return None
    capacities = [
        capacity
        for variant in variants
        if (capacity := normalize_numeric(variant.parametros_clave.get(field)))
        is not None
    ]
    if not capacities:
        return None
    return f"{field} de {min(capacities):.12g} a {max(capacities):.12g}"


def _count_values(values: Counter[str]) -> str:
    """List distinct values with their counts, most frequent first."""
    ordered = sorted(values.items(), key=lambda item: (-item[1], item[0]))
    text = ", ".join(f"{v} ({n})" for v, n in ordered[:MAX_SUMMARY_VALUES])
    hidden = len(ordered) - MAX_SUMMARY_VALUES
    return f"{text} y {hidden} más" if hidden > 0 else text


def _cut_header(
    results: List[CatalogProduct], shown: int, filters: SearchFilters
) -> List[str]:
    """Explain what a cut list leaves out and how to find it.

    Args:
        results: Every matching product, including the ones left out.
        shown: Number of products listed.
        filters: Filters that produced the results.

    Returns:
        The header lines, with a summary of all the matches.
    """
    order = []
    if filters.modelo_contiene:
        order.append(f"modelo más parecido a '{filters.modelo_contiene}'")
    if filters.target_capacity is not None:
        order.append(f"capacidad más cercana a {filters.target_capacity:.12g}")
    if filters.fabricante:
        order.append(f"fabricante más parecido a '{filters.fabricante}'")
    order.append("orden del catálogo")

    matches = [(p, _matching_variants(p, filters)) for p in results]
    type_field = TYPE_FIELD_BY_CATEGORY.get(filters.categoria.lower())
    types: Counter[str] = Counter()
    if type_field:
        for product, variants in matches:
            common = product.parametros_comunes.get(type_field)
            values = [v.parametros_clave.get(type_field, common) for v in variants]
            types.update({value for value in values if isinstance(value, str)})

    lines = [
        f"Se encontraron {len(results)} producto(s) en la categoría "
        f"'{filters.categoria}'. Aquí se listan solo {shown}, por: "
        f"{', luego '.join(order)}.",
        f"IMPORTANTE: otros {len(results) - shown} producto(s) también coinciden y "
        "no aparecen en la lista. Que un producto, marca o capacidad no aparezca "
        "aquí NO significa que no exista en el catálogo: antes de decir que no hay, "
        "repite buscar_producto con fabricante, capacidad_min/capacidad_max, tipo o "
        "modelo_contiene. Si respondes con esta lista, di que hay más opciones.",
        "Resumen de todas las coincidencias:",
        f"- Fabricantes: {_count_values(Counter(p.fabricante for p in results))}",
    ]
    capacities = _capacity_range(
        filters.categoria, (v for _, variants in matches for v in variants)
    )
    if capacities:
        lines.append(f"- Capacidad: {capacities}")
    if types:
        lines.append(f"- Tipos: {_count_values(types)}")
    return lines
