from __future__ import annotations

from typing import TYPE_CHECKING

from elastictabstops import Table

from batch import Batch, Slurry, UMFComparison, UMFMetrics, safe_div, seger_group_sums
from ingredient_api import ResolutionResult
from ontology import StudioMaterial
from state import MaterialMappings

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


def _metric_rows(metrics: UMFMetrics) -> list[tuple[str, str]]:
    stull = metrics.stull_region
    if metrics.stull_notes:
        stull = f"{stull} ({metrics.stull_notes})"
    return [
        ("SiO2:Al2O3", f"{metrics.sio2_al2o3:.6f}"),
        ("R2O:RO", f"{metrics.r2o_ro:.6f}"),
        ("LOI (%)", f"{metrics.loi:.6f}"),
        (f"COE ({metrics.coe_model}, {metrics.coe_units})", f"{metrics.coe:.6f}"),
        ("Stull region", stull),
    ]


def format_umf_table(
    heading: str, rows: list[tuple[str, float, float]], flux_moles: float, metrics: UMFMetrics | None = None,
) -> str:
    table = [[oxide, f"{moles:.6f}", f"{umf:.6f}"] for oxide, moles, umf in rows]
    table.append(["FluxTotal", f"{flux_moles:.6f}", ""])
    groups = seger_group_sums({oxide: value for oxide, _moles, value in rows})
    flux_total = groups["RO"] + groups["R2O"]
    ratios = {
        "RO/R2O": safe_div(groups["RO"], groups["R2O"]),
        "(RO+R2O)/R2O3": safe_div(flux_total, groups["R2O3"]),
        "RO2/R2O3": safe_div(groups["RO2"], groups["R2O3"]),
        "RO2/(RO+R2O)": safe_div(groups["RO2"], flux_total),
    }
    groups["Flux"] = flux_total
    output = [
        heading,
        format_text_table(["oxide", "moles", "umf"], table),
        "\nSeger groups:",
        format_text_table(["group", "value"], [[name, f"{value:.6f}"] for name, value in groups.items()]),
        "\nFlux ratios:",
        format_text_table(["ratio", "value"], [[name, f"{value:.6f}"] for name, value in ratios.items()]),
    ]
    if metrics is not None:
        output.extend(["\nGlaze metrics:", format_text_table(["metric", "value"], [list(row) for row in _metric_rows(metrics)])])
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
        weights = ", ".join(f"{corner}={weight * 100:.6g}%" for corner, weight in zip("ABC", point.weights))
        location = "" if point.row is None or point.col is None else f"row {point.row + 1}, column {point.col + 1}; "
        output.append(f"{point.recipe.name} ({location}{weights}):")
        rows = [[line.role, line.original_name, f"{line.amount:.6g}"] for line in point.recipe.lines]
        output.append(format_text_table(["role", "name", "parts"], rows) if rows else "(no ingredients)")
        output.extend(_format_umf_summary(
            "Base UMF (additions excluded):", point.umf_rows, point.flux_moles, point.metrics,
        ))
        output.append("")
    return "\n".join(output).rstrip()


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


def format_batch(batch: Batch) -> str:
    heading = "Rendered studio recipe from" if batch.mode == "strict" else "Solved studio recipe from"
    output = [f"{heading}: {batch.source}"]
    if batch.name:
        output.append(f"Name: {batch.name}")
    if batch.weight_amount is not None and batch.weight_unit is not None:
        basis = "dry total" if batch.weight_mode == "total" else "dry base (additions extra)"
        output.append(f"Batch: {batch.weight_amount:.6g} {batch.weight_unit} {basis}")
    if batch.anchor_name is not None and batch.anchor_amount is not None and batch.anchor_unit is not None:
        output.append(f"Scaled on: {batch.anchor_name}={batch.anchor_amount:.6g} {batch.anchor_unit}")
    role_order = {"base": 0, "addition": 1}
    unit = batch.weight_unit or batch.anchor_unit or "parts"
    rows = []
    for line, amount in sorted(
        batch.scaled_lines(),
        key=lambda pair: (role_order.get(pair[0].role, 99), pair[0].name.lower(), pair[0].name),
    ):
        contributions = ", ".join(f"{name}={fraction:.6g}" for name, fraction in sorted(line.contributions.items()))
        rows.append([line.role, line.name, f"{amount:.2f}", unit, contributions, line.derivation_reason])
    output.extend(["\nStudio recipe:", format_text_table(["role", "name", "amount", "unit", "contributions", "reason"], rows)])
    output.append(f"\nDry total: {batch.dry_weight():.2f} {unit}")
    if (slurry := batch.slurry()) is not None:
        output.append(_format_slurry(slurry))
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
        if item.notes:
            output.append(f"  notes: {item.notes}")
    if not studio.inventory.items:
        output.append("  (none)")
    output.append(format_aliases(studio.mappings))
    return "\n".join(output)
