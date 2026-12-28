from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from batch import UMFMetrics
from errors import ValidationError
from recipe import Recipe, SourceRecipeLine
from studio import Studio
from utils import norm_key


@dataclass
class BlendPoint:
    """One blended recipe; weights follow corner order and indices are zero-based."""

    index: int
    weights: tuple[float, ...]
    recipe: Recipe
    umf_rows: list[tuple[str, float, float]] | None = None
    flux_moles: float | None = None
    metrics: UMFMetrics | None = None
    row: int | None = None
    col: int | None = None


def _intervals(steps: int, label: str = "steps") -> int:
    if isinstance(steps, bool) or not isinstance(steps, int) or steps < 2:
        raise ValidationError(f"Blend {label} must be an integer of at least 2.")
    return steps - 1


def _blend_recipe(corners: list[tuple[Recipe, float]], weights: tuple[float, ...], name: str) -> Recipe:
    merged: dict[tuple[str, str, str], tuple[str, float]] = {}
    for (recipe, scale), weight in zip(corners, weights):
        if not weight:
            continue
        for line in recipe.lines:
            if not line.amount:
                continue
            provider = line.provider if recipe.provider == "blend" else recipe.provider
            key = (line.role, provider, norm_key(line.original_name))
            display_name, amount = merged.get(key, (line.original_name, 0.0))
            merged[key] = (display_name, amount + line.amount * scale * weight)

    lines = []
    for (role, provider, _), (display_name, amount) in sorted(merged.items(), key=lambda item: item[0][0] != "base"):
        if amount:
            lines.append(SourceRecipeLine(display_name, amount, role, provider, len(lines)))
    return Recipe(name, "blend", name, lines)


def _blend(
    sources: tuple[Recipe | Path | str, ...],
    coordinates: Iterable[tuple[int | None, int | None, tuple[float, ...]]],
    label: str,
    studio: Studio | None,
    include_umf: bool,
) -> list[BlendPoint]:
    corners = []
    for source in sources:
        recipe = source if isinstance(source, Recipe) else Recipe.load(source)
        base_total = sum(line.amount for line in recipe.base_lines)
        corners.append((recipe, 100 / base_total if base_total > 0 else 1.0))
    if include_umf and studio is None:
        studio = Studio.load()

    points = []
    for index, (row, col, weights) in enumerate(coordinates):
        recipe = _blend_recipe(corners, weights, f"{label} blend point {index + 1}")
        point = BlendPoint(index, weights, recipe, row=row, col=col)
        if include_umf and studio is not None:
            point.umf_rows, point.flux_moles, point.metrics = studio.source_umf_summary(recipe, allow_flux_free=True)
        points.append(point)
    return points


def line_blend(
    recipe_a: Recipe | Path | str,
    recipe_b: Recipe | Path | str,
    *,
    steps: int = 5,
    studio: Studio | None = None,
    include_umf: bool = True,
) -> list[BlendPoint]:
    """Blend two recipes from pure A to pure B, including both endpoints."""
    n = _intervals(steps)
    coordinates = ((None, None, ((n - i) / n, i / n)) for i in range(steps))
    return _blend((recipe_a, recipe_b), coordinates, "Line", studio, include_umf)


def triaxial_blend(
    recipe_a: Recipe | Path | str,
    recipe_b: Recipe | Path | str,
    recipe_c: Recipe | Path | str,
    *,
    steps: int = 5,
    studio: Studio | None = None,
    include_umf: bool = True,
) -> list[BlendPoint]:
    """Blend three recipes in triangular rows, from A at the top to B–C at the bottom."""
    n = _intervals(steps)
    coordinates = (
        (row, col, ((n - row) / n, (row - col) / n, col / n))
        for row in range(steps)
        for col in range(row + 1)
    )
    return _blend((recipe_a, recipe_b, recipe_c), coordinates, "Triaxial", studio, include_umf)


def biaxial_blend(
    corner_a: Recipe | Path | str,
    corner_b: Recipe | Path | str,
    corner_c: Recipe | Path | str,
    corner_d: Recipe | Path | str,
    *,
    rows: int = 5,
    cols: int = 5,
    studio: Studio | None = None,
    include_umf: bool = True,
) -> list[BlendPoint]:
    """Bilinearly blend four corners (A top-left, B top-right, C bottom-left, D bottom-right), row by row."""
    n, m = _intervals(rows, "rows"), _intervals(cols, "cols")
    coordinates = (
        (row, col, tuple(
            share / (n * m)
            for share in ((n - row) * (m - col), (n - row) * col, row * (m - col), row * col)
        ))
        for row in range(rows)
        for col in range(cols)
    )
    return _blend((corner_a, corner_b, corner_c, corner_d), coordinates, "Biaxial", studio, include_umf)
