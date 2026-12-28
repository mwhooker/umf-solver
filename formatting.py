from __future__ import annotations

import csv
import math
from collections import Counter
from io import StringIO
from typing import TYPE_CHECKING

from elastictabstops import Table

from batch import Batch, BatchCost, OxideAnalysis, Slurry, UMFComparison, UMFMetrics, safe_div, seger_group_sums
from constants import FLUXES_DEFAULT
from ingredient_api import ResolutionResult
from ontology import StudioMaterial
from state import CustomMaterial, MaterialMappings, StudioInventory
from utils import norm_key

if TYPE_CHECKING:
    from blends import BlendPoint
    from recipe import Recipe
    from studio import RecipeInspection, Studio


def format_text_table(headers: list[str], rows: list[list[str]]) -> str:
    return str(Table([headers] + rows).to_spaces())


def describe_studio_material(item: StudioMaterial) -> str:
    parts = [f"{material}={fraction:.6g}" for material, fraction in sorted(item.contributions.items())]
    return ", ".join(parts)


def describe_resolution(match: ResolutionResult) -> str:
    parts = [f"status={match.status}"]
    if match.matched_concept:
        parts.append(f"concept={match.matched_concept}")
    if match.matched_material:
        parts.append(f"material={match.matched_material}")
    if match.matched_studio_material:
        parts.append(f"studio={match.matched_studio_material}")
    if match.candidate_materials:
        parts.append("candidates=" + ", ".join(match.candidate_materials))
    parts.append(f"reason={match.reason}")
    return "; ".join(parts)


def _metric_values(metrics: UMFMetrics) -> list[tuple[str, float | str]]:
    stull = metrics.stull_region
    if metrics.stull_notes:
        stull = f"{stull} ({metrics.stull_notes})"
    return [
        ("SiO2:Al2O3", metrics.sio2_al2o3),
        ("R2O:RO", metrics.r2o_ro),
        ("LOI (%)", metrics.loi),
        (f"COE ({metrics.coe_model}, {metrics.coe_units})", metrics.coe),
        ("Stull region", stull),
    ]


def _metric_rows(metrics: UMFMetrics) -> list[tuple[str, str]]:
    return [(name, value if isinstance(value, str) else f"{value:.6f}") for name, value in _metric_values(metrics)]


def _format_seger_summary(umf: dict[str, float]) -> list[str]:
    groups = seger_group_sums(umf)
    flux_total = groups["RO"] + groups["R2O"]
    ratios = {
        "RO/R2O": safe_div(groups["RO"], groups["R2O"]),
        "(RO+R2O)/R2O3": safe_div(flux_total, groups["R2O3"]),
        "RO2/R2O3": safe_div(groups["RO2"], groups["R2O3"]),
        "RO2/(RO+R2O)": safe_div(groups["RO2"], flux_total),
    }
    groups["Flux"] = flux_total
    return [
        "\nSeger groups:",
        format_text_table(["group", "value"], [[name, f"{value:.6f}"] for name, value in groups.items()]),
        "\nFlux ratios:",
        format_text_table(["ratio", "value"], [[name, f"{value:.6f}"] for name, value in ratios.items()]),
    ]


def format_umf_table(
    heading: str, rows: list[tuple[str, float, float]], flux_moles: float, metrics: UMFMetrics | None = None,
) -> str:
    table = [[oxide, f"{moles:.6f}", f"{umf:.6f}"] for oxide, moles, umf in rows]
    table.append(["FluxTotal", f"{flux_moles:.6f}", ""])
    output = [
        heading,
        format_text_table(["oxide", "moles", "umf"], table),
        *_format_seger_summary({oxide: value for oxide, _moles, value in rows}),
    ]
    if metrics is not None:
        output.extend(["\nGlaze metrics:", format_text_table(["metric", "value"], [list(row) for row in _metric_rows(metrics)])])
    return "\n".join(output)


def format_oxide_analysis_table(analysis: OxideAnalysis, metrics: UMFMetrics) -> str:
    heading = "Source oxide analysis (additions excluded):"
    if not analysis.umf:
        return f"{heading}\nNo base oxides to analyze."
    rows = [
        [oxide, f"{value:.6f}", f"{analysis.mole_percent[oxide]:.6f}", f"{analysis.weight_percent[oxide]:.6f}"]
        for oxide, value in analysis.umf.items()
    ]
    return "\n".join([
        heading,
        format_text_table(["Oxide", "UMF", "Mole %", "Weight %"], rows),
        f"Formula Weight: {analysis.formula_weight:.6f} g/mol",
        *_format_seger_summary(analysis.umf),
        "\nGlaze metrics:",
        format_text_table(["metric", "value"], [list(row) for row in _metric_rows(metrics)]),
    ])


def _comparison_cells(
    values: list[float], precision: int = 6, *, basis_matches: list[bool] | None = None,
) -> list[str]:
    first = values[0]
    cells = [f"{first:.{precision}f}" if math.isfinite(first) else "—"]
    for index, value in enumerate(values[1:], start=1):
        delta = value - first if basis_matches is None or basis_matches[index] else math.nan
        if math.isfinite(delta) and round(delta, precision) == 0:
            delta = 0.0
        cells.extend([
            f"{value:.{precision}f}" if math.isfinite(value) else "—",
            f"{delta:+.{precision}f}" if math.isfinite(delta) else "—",
        ])
    return cells


def format_recipe_comparison(
    summaries: list[tuple[Recipe, OxideAnalysis, UMFMetrics]], oxides: list[str], *, include_analysis: bool,
) -> str:
    output = ["Recipe comparison:"]
    columns = ["#1"]
    ingredient_names: dict[tuple[str, str], str] = {}
    ingredient_amounts = []
    has_base = []
    for index, (recipe, _, _) in enumerate(summaries, start=1):
        output.append(f"  #{index}: {recipe.name or recipe.source}")
        if index > 1:
            columns.extend([f"#{index}", f"Δ #{index} vs #1"])
        base_total = sum(line.amount for line in recipe.base_lines)
        has_base.append(base_total > 0)
        scale = 100 / base_total if has_base[-1] else 1.0
        amounts: dict[tuple[str, str], float] = {}
        for line in recipe.lines:
            key = (line.role, norm_key(line.original_name))
            ingredient_names.setdefault(key, line.original_name)
            amounts[key] = amounts.get(key, 0.0) + line.amount * scale
        ingredient_amounts.append(amounts)

    basis_matches = [present == has_base[0] for present in has_base]
    ingredient_rows = []
    for key in sorted(ingredient_names, key=lambda key: (key[0] != "base", key[1])):
        values = [amounts.get(key, 0.0) for amounts in ingredient_amounts]
        ingredient_rows.append([key[0], ingredient_names[key], *_comparison_cells(values, 2, basis_matches=basis_matches)])
    output.extend([
        "\nIngredients (parts per 100 dry base, when present):",
        format_text_table(["Role", "Ingredient", *columns], ingredient_rows),
    ])

    analyses = [analysis for _, analysis, _ in summaries]
    present = [oxide for oxide in oxides if any(oxide in analysis.umf for analysis in analyses)]
    sections = [("UMF", [analysis.umf for analysis in analyses])]
    if include_analysis:
        sections.extend([
            ("Mole %", [analysis.mole_percent for analysis in analyses]),
            ("Weight %", [analysis.weight_percent for analysis in analyses]),
        ])
    for heading, compositions in sections:
        rows = [
            [oxide, *_comparison_cells([values.get(oxide, 0.0) if values else math.nan for values in compositions])]
            for oxide in present
        ]
        output.extend([
            f"\n{heading} (additions excluded):",
            format_text_table(["Oxide", *columns], rows) if rows else "No base oxides to analyze.",
        ])

    metrics = [metrics for _, _, metrics in summaries]
    metric_rows = []
    if include_analysis:
        formula_weights = [analysis.formula_weight if analysis.umf else math.nan for analysis in analyses]
        metric_rows.append(["Formula Weight (g/mol)", *_comparison_cells(formula_weights)])
    for column in zip(*(_metric_values(metric) for metric in metrics)):
        name = column[0][0]
        values = [value for _, value in column]
        if name == "Stull region":
            regions = [metric.stull_region for metric in metrics]
            cells = [
                cell for value, region in zip(values[1:], regions[1:])
                for cell in (str(value), "same" if region == regions[0] else "changed")
            ]
            metric_rows.append([name, str(values[0]), *cells])
        else:
            metric_rows.append([name, *_comparison_cells([float(value) for value in values])])
    output.extend(["\nGlaze metrics:", format_text_table(["Metric", *columns], metric_rows)])
    return "\n".join(output)


def format_umf_comparison(comparison: UMFComparison) -> str:
    heading = "Base UMF comparison (additions excluded):"
    if not comparison.rows:
        return f"{heading}\nNo base ingredients to compare."
    rows = [
        [row.oxide, f"{row.source_umf:.6f}", f"{row.result_umf:.6f}", f"{row.error:.6f}", f"{row.limit:.6f}"]
        for row in comparison.rows
    ]
    output = [
        heading,
        format_text_table(["oxide", f"{comparison.source_label} UMF", "result UMF", "abs. error", "limit"], rows),
    ]
    if comparison.source_metrics is not None and comparison.result_metrics is not None:
        source_rows = _metric_rows(comparison.source_metrics)
        result_rows = _metric_rows(comparison.result_metrics)
        metric_rows = [[name, source, result] for (name, source), (_, result) in zip(source_rows, result_rows)]
        output.extend(["\nGlaze metrics:", format_text_table(["metric", comparison.source_label, "result"], metric_rows)])
    return "\n".join(output)


def _format_umf_summary(
    title: str, rows: list[tuple[str, float, float]] | None, flux_moles: float | None, metrics: UMFMetrics | None,
) -> list[str]:
    if rows is not None and flux_moles is not None:
        return [format_umf_table(title, rows, flux_moles, metrics)]
    if metrics is None:
        return []
    reason = "no flux oxides" if flux_moles == 0.0 else "no base ingredients"
    return [
        f"Base UMF unavailable ({reason}).",
        "Glaze metrics:",
        format_text_table(["metric", "value"], [list(row) for row in _metric_rows(metrics)]),
    ]


def format_blend(points: list[BlendPoint]) -> str:
    output = []
    for point in points:
        weights = ", ".join(f"{corner}={weight * 100:.6g}%" for corner, weight in zip("ABCD", point.weights))
        location = "" if point.row is None or point.col is None else f"row {point.row + 1}, column {point.col + 1}; "
        output.append(f"{point.recipe.name} ({location}{weights}):")
        rows = [[line.role, line.original_name, f"{line.amount:.6g}"] for line in point.recipe.lines]
        output.append(format_text_table(["role", "name", "parts"], rows) if rows else "(no ingredients)")
        output.extend(_format_umf_summary(
            "Base UMF (additions excluded):", point.umf_rows, point.flux_moles, point.metrics,
        ))
        output.append("")
    return "\n".join(output).rstrip()


def _csv_text(rows: list[list[object]]) -> str:
    buffer = StringIO()
    csv.writer(buffer).writerows(
        [("" if not math.isfinite(cell) else f"{cell:.10g}") if isinstance(cell, float) else cell for cell in row]
        for row in rows
    )
    return buffer.getvalue()


def format_blend_csv(points: list[BlendPoint]) -> str:
    """One row per test tile; chemistry columns appear when the points carry metrics."""
    ingredients: dict[tuple[str, str, str], str] = {}
    tiles = []
    for point in points:
        amounts = {}
        for line in point.recipe.lines:
            key = (line.role, line.provider, norm_key(line.original_name))
            ingredients.setdefault(key, line.original_name)
            amounts[key] = line.amount
        tiles.append(amounts)
    keys = sorted(ingredients, key=lambda key: key[0] != "base")
    labels = Counter((role, ingredients[role, provider, name].lower()) for role, provider, name in keys)
    headers = [
        f"{role}: {ingredients[role, provider, name]}"
        + (f" [{provider}]" if labels[role, ingredients[role, provider, name].lower()] > 1 else "")
        for role, provider, name in keys
    ]

    seen = dict.fromkeys(oxide for point in points for oxide, _, _ in point.umf_rows or [])
    oxides = sorted(seen, key=lambda oxide: FLUXES_DEFAULT.index(oxide) if oxide in FLUXES_DEFAULT else len(FLUXES_DEFAULT))
    metric_names = next(([name for name, _ in _metric_values(p.metrics)] for p in points if p.metrics is not None), [])

    corners = "ABCD"[:len(points[0].weights)] if points else ""
    table: list[list[object]] = [[
        "tile", "row", "column", *(f"{corner} %" for corner in corners), *headers,
        *(f"UMF {oxide}" for oxide in oxides), *metric_names,
    ]]
    for point, amounts in zip(points, tiles):
        umf = None if point.umf_rows is None else {oxide: value for oxide, _, value in point.umf_rows}
        table.append([
            point.index + 1,
            "" if point.row is None else point.row + 1,
            "" if point.col is None else point.col + 1,
            *(float(weight * 100) for weight in point.weights),
            *(float(amounts.get(key, 0.0)) for key in keys),
            *("" if umf is None else float(umf.get(oxide, 0.0)) for oxide in oxides),
            *([] if point.metrics is None else [value for _, value in _metric_values(point.metrics)]),
        ])
    return _csv_text(table)


def format_inspection(inspection: RecipeInspection) -> str:
    recipe = inspection.recipe
    output = [f"Imported recipe from: {recipe.source}"]
    if recipe.name:
        output.append(f"Name: {recipe.name}")
    output.append(f"Provider: {recipe.provider}")
    for label, value in (
        ("Cone", recipe.cone),
        ("Atmosphere", recipe.atmosphere),
        ("Surface", recipe.surface),
        ("Transparency", recipe.transparency),
        ("Tags", ", ".join(recipe.tags)),
        ("Notes", recipe.notes),
    ):
        if value:
            output.append(f"{label}: {value}")
    output.append("\nSource recipe lines and resolution analysis:")
    for line, match in inspection.resolutions:
        output.append(f"  [{line.role}] {line.original_name}: {line.amount:.6g}")
        output.append(f"    {describe_resolution(match)}")
    summary = _format_umf_summary(
        "Source UMF (additions excluded):",
        inspection.source_umf_rows, inspection.source_flux_moles, inspection.source_metrics,
    )
    if summary:
        output.extend(["", *summary])
    return "\n".join(output)


def format_library(recipes: list[Recipe]) -> str:
    if not recipes:
        return "(no saved recipes)"
    return format_text_table(
        ["name", "cone", "atmosphere", "surface", "transparency", "tags"],
        [[recipe.name or "", recipe.cone or "", recipe.atmosphere or "", recipe.surface or "",
          recipe.transparency or "", ", ".join(recipe.tags)] for recipe in recipes],
    )


def _format_slurry(slurry: Slurry) -> str:
    unit = slurry.unit or "parts"

    def water(weight: float) -> str:
        milliliters = slurry.milliliters(weight)
        volume = "" if milliliters is None else f" ({milliliters:.1f} mL)"
        return f"{weight:.2f} {unit}{volume}"

    output = [f"Water: {water(slurry.water_weight)}"]
    if slurry.stock_liquid_weight > 1e-9:
        output.append(f"  from stock solutions: {water(slurry.stock_liquid_weight)}")
        output.append(f"  to add: {water(slurry.water_to_add)}")
    output.append(f"Wet slurry total: {slurry.total_weight:.2f} {unit}")
    if slurry.volume_ml is not None:
        output.append(f"Estimated slurry volume: {slurry.volume_ml:.1f} mL")
    output.extend([
        f"Effective water: {slurry.water_percent:.2f}% of dry weight",
        f"Effective SG: {slurry.sg:.3f} (powder density {slurry.powder_density:.6g} g/cm³)",
    ])
    return "\n".join(output)


def _batch_rows(batch: Batch) -> list[tuple[str, str, float, str, str, str]]:
    role_order = {"base": 0, "addition": 1}
    unit = batch.weight_unit or batch.anchor_unit or "parts"
    rows = []
    for line, amount in sorted(
        batch.scaled_lines(),
        key=lambda pair: (role_order.get(pair[0].role, 99), pair[0].name.lower(), pair[0].name),
    ):
        contributions = ", ".join(f"{name}={fraction:.6g}" for name, fraction in sorted(line.contributions.items()))
        rows.append((line.role, line.name, amount, unit, contributions, line.derivation_reason))
    return rows


def format_batch_csv(batch: Batch) -> str:
    """One row per weighed material, plus the water to add when slurry water was requested."""
    rows: list[list[object]] = [["role", "name", "amount", "unit", "contributions", "reason"]]
    rows.extend(list(row) for row in _batch_rows(batch))
    if (slurry := batch.slurry()) is not None:
        rows.append(["water", "Water to add", float(slurry.water_to_add), slurry.unit or "parts", "", ""])
    return _csv_text(rows)


def _format_batch_cost(cost: BatchCost) -> str:
    output = ["\nBatch cost:"]
    for name, amount in sorted(cost.ingredient_costs.items(), key=lambda pair: pair[0].casefold()):
        output.append(f"  {name}: ${amount:.2f}")
    if cost.total_cost is not None:
        label = "Priced subtotal" if cost.unpriced_materials else "Total"
        output.append(f"  {label}: ${cost.total_cost:.2f}")
    elif cost.cost_per_kg_dry is not None:
        output.append("  Use --weight or --anchor to calculate a batch total.")
    else:
        output.append("  No ingredient prices available.")
    if cost.cost_per_kg_dry is not None:
        suffix = " (priced materials only)" if cost.unpriced_materials else ""
        output.append(f"  Cost per kg dry: ${cost.cost_per_kg_dry:.2f}{suffix}")
    if cost.unpriced_materials:
        output.append(f"  Warning: unpriced materials: {', '.join(cost.unpriced_materials)}")
    return "\n".join(output)


def format_batch(batch: Batch, *, inventory: StudioInventory | None = None, show_cost: bool = False) -> str:
    heading = "Rendered studio recipe from" if batch.mode == "strict" else "Solved studio recipe from"
    output = [f"{heading}: {batch.source}"]
    if batch.name:
        output.append(f"Name: {batch.name}")
    if batch.weight_amount is not None and batch.weight_unit is not None:
        basis = "dry total" if batch.weight_mode == "total" else "dry base (additions extra)"
        output.append(f"Batch: {batch.weight_amount:.6g} {batch.weight_unit} {basis}")
    if batch.anchor_name is not None and batch.anchor_amount is not None and batch.anchor_unit is not None:
        output.append(f"Scaled on: {batch.anchor_name}={batch.anchor_amount:.6g} {batch.anchor_unit}")
    unit = batch.weight_unit or batch.anchor_unit or "parts"
    rows = [[role, name, f"{amount:.2f}", *rest] for role, name, amount, *rest in _batch_rows(batch)]
    output.extend(["\nStudio recipe:", format_text_table(["role", "name", "amount", "unit", "contributions", "reason"], rows)])
    output.append(f"\nDry total: {batch.dry_weight():.2f} {unit}")
    if (slurry := batch.slurry()) is not None:
        output.append(_format_slurry(slurry))
    if inventory is not None:
        cost = batch.cost(inventory)
        if show_cost or cost.total_cost is not None or cost.cost_per_kg_dry is not None:
            output.append(_format_batch_cost(cost))
    return "\n".join(output)


def format_aliases(mappings: MaterialMappings) -> str:
    output = ["Aliases:"]
    for item in sorted(mappings.items, key=lambda item: item.source_term.lower()):
        output.append(f"  {item.source_term} -> {item.material}")
    if not mappings.items:
        output.append("  (none)")
    return "\n".join(output)


def format_studio(studio: Studio) -> str:
    output = ["Studio materials:"]
    for item in sorted(studio.inventory.items, key=lambda item: item.name.lower()):
        output.append(item.name)
        output.append(f"  contributions: {describe_studio_material(item)}")
        if item.price_per_kg is not None:
            output.append(f"  price: ${item.price_per_kg:.2f}/kg")
        if item.notes:
            output.append(f"  notes: {item.notes}")
    if not studio.inventory.items:
        output.append("  (none)")
    output.append(format_aliases(studio.mappings))
    return "\n".join(output)


def format_custom_material(item: CustomMaterial, loi: float) -> str:
    output = [item.name, "  Oxides (wt%):"]
    output.extend(f"    {oxide}: {value:.6g}" for oxide, value in sorted(item.oxides.items()))
    qualifier = " (estimated)" if item.loi is None else ""
    output.append(f"  LOI: {loi:.6g}%{qualifier}")
    if item.notes:
        output.append(f"  Notes: {item.notes}")
    return "\n".join(output)
