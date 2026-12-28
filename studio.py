from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

from batch import (
    WEIGHT_MODES,
    Batch,
    OxideAnalysis,
    UMFMetrics,
    calculate_oxide_analysis,
    calculate_umf_metrics,
    compare_base_umf,
    compare_target_umf,
    normalize_target_umf,
    parse_batch_quantity,
    parse_scale_target,
    parse_unit_price,
    parse_water_percent,
    umf_table_rows,
)
from constants import DEFAULT_POWDER_DENSITY, DEFAULT_TARGETS, FLUXES_DEFAULT
from db import OxideDB
from errors import DatabaseError, ResolutionError, SolverError, ValidationError
from formatting import format_umf_comparison
from ingredient_api import IngredientResolver, ResolutionResult
from library import RecipeLibrary
from ontology import OntologyCatalog, StudioMaterial, StudioRecipeLine
from recipe import Recipe, SourceRecipeLine
from solver import solve_base_reformulation, solve_target_umf
from state import CustomMaterial, CustomMaterials, MaterialMappings, StudioInventory
from utils import norm_key, normalize


SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "umf_data"
DEFAULT_DB_PATH = DATA_DIR / "data.csv"
DEFAULT_CATALOG_PATH = DATA_DIR / "ontology_catalog.json"
DEFAULT_STATE_DIR = SCRIPT_DIR / ".umf_state"
DEFAULT_SOLVE_TOLERANCE = 0.25
INVENTORY_FILENAME = "studio_inventory.json"
MAPPINGS_FILENAME = "material_mappings.json"
CUSTOM_MATERIALS_FILENAME = "custom_materials.json"


@dataclass
class RecipeInspection:
    recipe: Recipe
    resolutions: list[tuple[SourceRecipeLine, ResolutionResult]]
    source_umf_rows: list[tuple[str, float, float]] | None = None
    source_flux_moles: float | None = None
    source_metrics: UMFMetrics | None = None


@dataclass
class Studio:
    state_dir: Path
    db: OxideDB
    catalog: OntologyCatalog
    inventory: StudioInventory
    mappings: MaterialMappings
    custom_materials: CustomMaterials = field(default_factory=CustomMaterials)
    _base_db: OxideDB = field(init=False, repr=False)
    resolver: IngredientResolver = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._base_db = self.db
        self.db = self._db_with_custom_materials(self.custom_materials)
        self.resolver = IngredientResolver(self.db, self.catalog, self.inventory, self.mappings)

    @classmethod
    def load(
        cls,
        state_dir: Path | str | None = None,
        db_path: Path | None = None,
        catalog_path: Path | None = None,
    ) -> Studio:
        directory = Path(state_dir if state_dir is not None else os.environ.get("UMF_STATE_DIR") or DEFAULT_STATE_DIR)
        db = OxideDB.load(db_path if db_path is not None else DEFAULT_DB_PATH)
        catalog_file = catalog_path if catalog_path is not None else DEFAULT_CATALOG_PATH
        try:
            catalog = OntologyCatalog.load(catalog_file)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise DatabaseError(f"Cannot load ontology catalog at {catalog_file}: {exc}") from exc
        try:
            inventory = StudioInventory.load(directory / INVENTORY_FILENAME)
            mappings = MaterialMappings.load(directory / MAPPINGS_FILENAME)
            custom_materials = CustomMaterials.load(directory / CUSTOM_MATERIALS_FILENAME, db)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ValidationError) as exc:
            raise ValidationError(f"Cannot load studio state at {directory}: {exc}") from exc
        return cls(directory, db, catalog, inventory, mappings, custom_materials)

    @property
    def inventory_path(self) -> Path:
        return self.state_dir / INVENTORY_FILENAME

    @property
    def mappings_path(self) -> Path:
        return self.state_dir / MAPPINGS_FILENAME

    @property
    def custom_materials_path(self) -> Path:
        return self.state_dir / CUSTOM_MATERIALS_FILENAME

    @property
    def library(self) -> RecipeLibrary:
        return RecipeLibrary(self.state_dir, studio=self)

    def _save_state(self, state: StudioInventory | MaterialMappings | CustomMaterials, path: Path) -> None:
        try:
            state.save(path)
        except OSError as exc:
            raise ValidationError(f"Cannot save studio state at {path}: {exc}") from exc

    def save(self) -> None:
        self._save_state(self.inventory, self.inventory_path)
        self._save_state(self.mappings, self.mappings_path)
        self._save_state(self.custom_materials, self.custom_materials_path)

    def _db_with_custom_materials(self, custom: CustomMaterials) -> OxideDB:
        return self._base_db.with_material_analyses(
            {item.name: item.oxides for item in custom.items},
            {item.name: item.loi for item in custom.items if item.loi is not None},
        )

    def _replace_custom_materials(self, custom: CustomMaterials, save: bool) -> None:
        db = self._db_with_custom_materials(custom)
        if save:
            self._save_state(custom, self.custom_materials_path)
        self.custom_materials = custom
        self.db = self.resolver.db = db

    def add_custom_material(
        self, name: str, oxides: Mapping[str, float], loi: float | None = None, notes: str = "", save: bool = True,
    ) -> CustomMaterial:
        custom = CustomMaterials(self.custom_materials.items.copy())
        item = custom.add(self._base_db, name, oxides, loi, notes)
        self._replace_custom_materials(custom, save)
        return item

    def get_custom_material(self, name: str) -> CustomMaterial | None:
        return self.custom_materials.get(name)

    def list_custom_materials(self) -> list[CustomMaterial]:
        return sorted(self.custom_materials.items, key=lambda item: norm_key(item.name))

    def remove_custom_material(self, name: str, save: bool = True) -> bool:
        item = self.get_custom_material(name)
        if item is None:
            return False
        custom = CustomMaterials([entry for entry in self.custom_materials.items if entry is not item])
        self._replace_custom_materials(custom, save)
        return True

    def add_material(
        self, name: str, material: str | None = None, contains: list[str] | None = None,
        notes: str = "", save: bool = True,
    ) -> StudioMaterial:
        if not normalize(name):
            raise ValidationError("Studio material name cannot be empty.")
        if material is None and not contains and self.db.has_material(normalize(name)):
            material = name
        contributions = _parse_inventory_contributions(self.db, material, contains)
        try:
            item = self.inventory.add(name, contributions=contributions, notes=notes)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if save:
            self._save_state(self.inventory, self.inventory_path)
        return item

    def remove_material(self, name: str, save: bool = True) -> bool:
        removed = self.inventory.remove(name)
        if removed and save:
            self._save_state(self.inventory, self.inventory_path)
        return removed

    def set_price(self, name: str, price: str, save: bool = True) -> StudioMaterial:
        item = self.inventory.find_by_name(name)
        if item is None:
            raise ValidationError(f"Studio material not found: {name}")
        item.price_per_kg = parse_unit_price(price)
        if save:
            self._save_state(self.inventory, self.inventory_path)
        return item

    def set_alias(self, source_term: str, material: str, save: bool = True) -> None:
        if not normalize(source_term):
            raise ValidationError("Alias source term cannot be empty.")
        canonical = normalize(material)
        if not self.db.has_material(canonical):
            raise DatabaseError(f"Canonical material not found in DB: {canonical}")
        self.mappings.set(source_term, canonical)
        if save:
            self._save_state(self.mappings, self.mappings_path)

    def remove_alias(self, source_term: str, save: bool = True) -> bool:
        removed = self.mappings.remove(source_term)
        if removed and save:
            self._save_state(self.mappings, self.mappings_path)
        return removed

    def resolve(self, term: str, provider: str = "generic") -> ResolutionResult:
        return self.resolver.resolve(term, provider)

    def _source_resolver(self) -> IngredientResolver:
        return IngredientResolver(self.db, self.catalog, StudioInventory(), self.mappings)

    def inspect(self, recipe_or_source: Recipe | Path | str, *, include_umf: bool = False) -> RecipeInspection:
        recipe = recipe_or_source if isinstance(recipe_or_source, Recipe) else Recipe.load(recipe_or_source)
        inspection = RecipeInspection(recipe, [
            (line, self.resolve(line.original_name, _recipe_line_provider(recipe, line))) for line in recipe.lines
        ])
        if include_umf:
            inspection.source_umf_rows, inspection.source_flux_moles, inspection.source_metrics = self.source_umf_summary(recipe)
        return inspection

    def source_umf(self, recipe: Recipe) -> tuple[list[tuple[str, float, float]] | None, float | None]:
        materials = self._source_umf_materials(recipe)
        if not materials:
            return None, None
        return umf_table_rows(self.db, materials)

    def source_umf_summary(
        self, recipe: Recipe, *, allow_flux_free: bool = False,
    ) -> tuple[list[tuple[str, float, float]] | None, float | None, UMFMetrics]:
        materials = self._source_umf_materials(recipe)
        if not materials:
            rows, flux_moles = None, None
        elif allow_flux_free and not self._has_flux(materials):
            rows, flux_moles = None, 0.0
        else:
            rows, flux_moles = umf_table_rows(self.db, materials)
        return rows, flux_moles, calculate_umf_metrics(self.db, materials)

    def source_analysis_summary(self, recipe: Recipe) -> tuple[OxideAnalysis, UMFMetrics]:
        materials = self._source_umf_materials(recipe)
        return calculate_oxide_analysis(self.db, materials), calculate_umf_metrics(self.db, materials)

    def _source_umf_materials(self, recipe: Recipe) -> dict[str, float]:
        materials, unresolved = _source_recipe_materials(self._source_resolver(), recipe)
        if unresolved:
            raise ResolutionError("Cannot compute source UMF:\n  - " + "\n  - ".join(unresolved))
        return materials

    def _parse_swaps(self, swaps: dict[str, str] | list[str] | None) -> dict[str, str]:
        if not swaps:
            return {}
        resolver = self._source_resolver()
        parsed: dict[str, str] = {}
        entries = swaps.items() if isinstance(swaps, dict) else (raw.split("=", 1) for raw in swaps)
        for entry in entries:
            if len(entry) != 2:
                raise ResolutionError(f"Invalid swap '{entry[0]}'. Use FROM=TO.")
            left_raw, right_raw = entry
            left = resolver.resolve(left_raw).matched_material
            right = resolver.resolve(right_raw).matched_material
            if left is None or not self.db.has_material(left):
                raise ResolutionError(f"Swap source does not resolve to a canonical material: {left_raw}")
            if right is None or not self.db.has_material(right):
                raise ResolutionError(f"Swap target does not resolve to a canonical material: {right_raw}")
            if left != right:
                parsed[left] = right
        return parsed

    def make_batch(
        self,
        recipe_or_source: Recipe | Path | str,
        *,
        strict: bool = False,
        swaps: dict[str, str] | list[str] | None = None,
        weight: str | None = None,
        anchor: str | None = None,
        max_materials: int = 6,
        tolerance: float = DEFAULT_SOLVE_TOLERANCE,
        weight_mode: str = "base",
        water: str | float | None = None,
        sg: float | None = None,
        powder_density: float = DEFAULT_POWDER_DENSITY,
    ) -> Batch:
        if weight is not None and anchor is not None:
            raise ValidationError("Use either --weight or --anchor, not both.")
        if not math.isfinite(tolerance) or tolerance < 0.0:
            raise ValidationError("Solve tolerance must be a finite, non-negative number.")
        if weight_mode not in WEIGHT_MODES:
            raise ValidationError(f"Unsupported weight mode: {weight_mode}. Use base or total.")
        water_percent = parse_water_percent(water)
        weight_amount, weight_unit = parse_batch_quantity(weight)
        anchor_name, anchor_amount, anchor_unit = parse_scale_target(anchor)
        recipe = recipe_or_source if isinstance(recipe_or_source, Recipe) else Recipe.load(recipe_or_source)
        substitutions = self._parse_swaps(swaps)
        if strict:
            batch, source = _render_strict_batch(self.resolver, self._source_resolver(), recipe, substitutions)
        else:
            batch, source = _solve_batch(self.resolver, recipe, max_materials, substitutions)
        result = batch.materials()
        # Strict rendering can weigh recipes with no computable UMF.
        if not strict or not source or (self._has_flux(source) and self._has_flux(result)):
            comparison = compare_base_umf(self.db, source, result, tolerance)
            batch.umf_comparison = comparison
            outside = comparison.outside_tolerance
            if outside and not strict:
                table = format_umf_comparison(comparison)
                raise SolverError(
                    f"Solved base UMF is out of tolerance for {', '.join(outside)}.\n{table}",
                    outside_tolerance=outside, comparison=table,
                )
        batch.weight_amount, batch.weight_unit = weight_amount, weight_unit
        batch.anchor_name, batch.anchor_amount, batch.anchor_unit = anchor_name, anchor_amount, anchor_unit
        batch.weight_mode, batch.water_percent = weight_mode, water_percent
        batch.sg, batch.powder_density = sg, powder_density
        if weight is not None or anchor is not None:
            batch.scaled_lines()
        batch.slurry()
        return batch

    def solve_target_umf(
        self,
        target_umf: dict[str, float],
        *,
        name: str | None = None,
        source: str = "target-umf",
        max_materials: int = 6,
        tolerance: float = DEFAULT_SOLVE_TOLERANCE,
        weight: str | None = None,
        anchor: str | None = None,
        weight_mode: str = "base",
        water: str | float | None = None,
        sg: float | None = None,
        powder_density: float = DEFAULT_POWDER_DENSITY,
        baseline_materials: dict[str, float] | None = None,
    ) -> Batch:
        """Synthesize a studio base from oxide moles, normalizing fluxes to unity."""
        if weight is not None and anchor is not None:
            raise ValidationError("Use either --weight or --anchor, not both.")
        if not math.isfinite(tolerance) or tolerance < 0.0:
            raise ValidationError("Solve tolerance must be a finite, non-negative number.")
        if weight_mode not in WEIGHT_MODES:
            raise ValidationError(f"Unsupported weight mode: {weight_mode}. Use base or total.")
        if not isinstance(max_materials, int) or max_materials < 1:
            raise ValidationError("Max materials must be a positive integer.")
        weight_amount, weight_unit = parse_batch_quantity(weight)
        anchor_name, anchor_amount, anchor_unit = parse_scale_target(anchor)
        water_percent = parse_water_percent(water)
        target = normalize_target_umf(self.db, target_umf)
        solve_stock = _solve_stock(self.inventory)
        if not solve_stock:
            raise SolverError("No available studio materials for target UMF synthesis.")

        if baseline_materials:
            baseline_mass = sum(baseline_materials.values())
            if not math.isfinite(baseline_mass) or baseline_mass <= 0 or any(v < 0 for v in baseline_materials.values()):
                raise ValidationError("Baseline material amounts must be non-negative with a finite, positive sum.")
            baseline_materials = {mat: 100 * (amount / baseline_mass) for mat, amount in baseline_materials.items()}
        solved = solve_target_umf(
            self.db, target, sorted(solve_stock), max_materials, [*self.db.oxides, "R2O"], FLUXES_DEFAULT,
            baseline_base_materials=baseline_materials or None,
        )
        lines = [
            StudioRecipeLine(
                name=solve_stock[material].name,
                contributions=solve_stock[material].contributions,
                amount=_studio_material_amount_for(solve_stock[material], material, amount),
                role="base",
                derivation_reason="target_umf_synthesis",
            )
            for material, amount in sorted(solved.items())
        ]
        batch = Batch(
            name=name, source=source, provider="target", lines=lines, mode="target",
            weight_amount=weight_amount, weight_unit=weight_unit, weight_mode=weight_mode,
            anchor_name=anchor_name, anchor_amount=anchor_amount, anchor_unit=anchor_unit,
            water_percent=water_percent, sg=sg, powder_density=powder_density,
        )
        comparison = compare_target_umf(self.db, target, batch.materials(), tolerance)
        batch.umf_comparison = comparison
        if outside := comparison.outside_tolerance:
            table = format_umf_comparison(comparison)
            raise SolverError(
                f"Solved base UMF is out of tolerance for {', '.join(outside)}.\n{table}",
                outside_tolerance=outside, comparison=table,
            )
        if weight is not None or anchor is not None:
            batch.scaled_lines()
        batch.slurry()
        return batch

    def _has_flux(self, materials: dict[str, float]) -> bool:
        moles = self.db.oxide_moles_from_recipe(materials)
        return sum(moles.get(oxide, 0.0) for oxide in FLUXES_DEFAULT) > 0.0


def _choose_unique_studio_material(inventory: StudioInventory, material: str, preferred_name: str | None = None) -> StudioMaterial | None:
    matches = [item for item in inventory.find_by_material(material) if item.sole_material() == normalize(material)]
    for item in matches:
        if item.name == preferred_name:
            return item
    if len(matches) == 1:
        return matches[0]
    return None


def _choose_unique_direct_substitute_material(
    catalog: OntologyCatalog,
    material: str,
    solve_stock: Dict[str, StudioMaterial],
    banned_materials: set[str],
) -> str | None:
    stocked = [
        substitute for substitute in catalog.direct_substitutes_for(material)
        if substitute in solve_stock and substitute not in banned_materials
    ]
    if len(stocked) == 1:
        return stocked[0]
    return None


def _parse_inventory_contributions(
    db: OxideDB,
    material: str | None,
    contains: List[str] | None,
) -> Dict[str, float]:
    if material is not None and contains:
        raise ValidationError("Use either material or contains, not both.")
    if material is not None:
        canonical = normalize(material)
        if not db.has_material(canonical):
            raise DatabaseError(f"Canonical material not found in DB: {canonical}")
        return {canonical: 1.0}
    if not contains:
        raise ValidationError("Inventory items need material or at least one contains MATERIAL=FRACTION entry.")

    contributions: Dict[str, float] = {}
    for raw in contains:
        if "=" not in raw:
            raise ValidationError(f"Invalid contribution '{raw}'. Use MATERIAL=FRACTION.")
        material_name, fraction_text = raw.split("=", 1)
        canonical = normalize(material_name)
        if not db.has_material(canonical):
            raise DatabaseError(f"Canonical material not found in DB: {canonical}")
        try:
            fraction = float(fraction_text)
        except ValueError as exc:
            raise ValidationError(f"Invalid fraction in contribution '{raw}'.") from exc
        if not math.isfinite(fraction) or fraction <= 0.0:
            raise ValidationError(f"Contribution fraction must be greater than zero: {raw}")
        contributions[canonical] = contributions.get(canonical, 0.0) + fraction

    if sum(contributions.values()) > 1.0 + 1e-9:
        raise ValidationError("Studio material contributions cannot sum to more than 1.0.")
    return contributions


def _studio_material_amount_for(item: StudioMaterial, material: str, target_amount: float) -> float:
    fraction = item.contribution_for(material)
    if fraction <= 0.0:
        raise ResolutionError(f"Studio material {item.name} does not supply canonical material {material}.")
    return target_amount / fraction


def _recipe_line_provider(recipe: Recipe, line: SourceRecipeLine) -> str:
    return line.provider if recipe.provider == "blend" else recipe.provider


def _source_recipe_materials(
    resolver: IngredientResolver,
    recipe: Recipe,
) -> Tuple[Dict[str, float], List[str]]:
    materials: Dict[str, float] = {}
    unresolved: List[str] = []

    for line in recipe.base_lines:
        match = resolver.resolve(line.original_name, provider=_recipe_line_provider(recipe, line))
        if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
            materials[match.matched_material] = materials.get(match.matched_material, 0.0) + line.amount
            continue
        unresolved.append(f"[{line.role}] {line.original_name}: {match.status}")

    return materials, unresolved


def _render_strict_batch(
    resolver: IngredientResolver,
    source_resolver: IngredientResolver,
    recipe: Recipe,
    substitutions: Dict[str, str] | None = None,
) -> tuple[Batch, dict[str, float]]:
    inventory = resolver.inventory
    substitutions = substitutions or {}

    rendered_lines: List[StudioRecipeLine] = []
    unresolved: List[str] = []
    source_base: dict[str, float] = {}

    for line in recipe.lines:
        provider = _recipe_line_provider(recipe, line)
        match = resolver.resolve(line.original_name, provider=provider)

        if line.role == "addition":
            if match.status == "exact_studio_material":
                studio_item = inventory.find_by_name(match.matched_studio_material or line.original_name)
                if studio_item is None:
                    unresolved.append(f"addition '{line.original_name}' matched a missing studio material")
                    continue
                rendered_lines.append(
                    StudioRecipeLine(
                        name=match.matched_studio_material or line.original_name,
                        contributions=studio_item.contributions,
                        amount=line.amount,
                        role="addition",
                        derivation_reason=match.status,
                    )
                )
                continue
            if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
                studio_item = _choose_unique_studio_material(inventory, match.matched_material, match.matched_studio_material)
                if studio_item is None:
                    unresolved.append(
                        f"addition '{line.original_name}' resolves to {match.matched_material} but has no unique studio material"
                    )
                    continue
                rendered_lines.append(
                    StudioRecipeLine(
                        name=studio_item.name,
                        contributions=studio_item.contributions,
                        amount=_studio_material_amount_for(studio_item, match.matched_material, line.amount),
                        role="addition",
                        derivation_reason=match.status,
                    )
                )
                continue
            unresolved.append(f"addition '{line.original_name}' is not directly resolvable: {match.status}")
            continue

        source_amount = line.amount
        canonical = source_resolver.resolve(line.original_name, provider=provider).matched_material
        if canonical is not None:
            source_base[canonical] = source_base.get(canonical, 0.0) + line.amount
        if match.status == "exact_studio_material":
            studio_item = inventory.find_by_name(match.matched_studio_material or line.original_name)
            if studio_item is None:
                unresolved.append(f"base '{line.original_name}' matched a missing studio material")
                continue
            if canonical is None:
                for material, fraction in studio_item.contributions.items():
                    source_base[material] = source_base.get(material, 0.0) + line.amount * fraction
            if match.matched_material not in substitutions:
                rendered_lines.append(
                    StudioRecipeLine(
                        name=studio_item.name,
                        contributions=studio_item.contributions,
                        amount=line.amount,
                        role="base",
                        derivation_reason=match.status,
                    )
                )
                continue
            source_amount *= studio_item.contribution_for(match.matched_material)

        if match.matched_material is not None:
            material = substitutions.get(match.matched_material, match.matched_material)
            studio_item = _choose_unique_studio_material(inventory, material, match.matched_studio_material)
            if studio_item is not None:
                rendered_lines.append(
                    StudioRecipeLine(
                        name=studio_item.name,
                        contributions=studio_item.contributions,
                        amount=_studio_material_amount_for(studio_item, material, source_amount),
                        role="base",
                        derivation_reason=(
                            f"forced_substitution:{match.matched_material}"
                            if material != match.matched_material
                            else match.status
                        ),
                    )
                )
                continue

            unresolved.append(
                f"base '{line.original_name}' resolves to {material} but has no unique studio stock; "
                f"use --swap '{match.matched_material}=STOCKED_MATERIAL' for an explicit 1:1 substitution "
                "or use batch without --strict to rebalance the base UMF"
            )
            continue

        unresolved.append(f"base '{line.original_name}' requires confirmation before resolution: {match.status}")

    if unresolved:
        raise ResolutionError("Cannot resolve source recipe:\n  - " + "\n  - ".join(unresolved))

    return Batch(
        name=recipe.name,
        source=recipe.source,
        provider=recipe.provider,
        lines=rendered_lines,
        mode="strict",
    ), source_base


def _solve_stock(inventory: StudioInventory, preferred_stock: set[str] | None = None) -> dict[str, StudioMaterial]:
    preferred_stock = preferred_stock or set()
    solve_stock: dict[str, StudioMaterial] = {}
    for item in sorted(
        inventory.items,
        key=lambda item: (item.name not in preferred_stock, item.contributions.get(item.sole_material()) != 1.0, item.name),
    ):
        material = item.sole_material()
        if material is not None and item.supplies_material(material):
            solve_stock.setdefault(material, item)
    return solve_stock


def _solve_batch(
    resolver: IngredientResolver,
    recipe: Recipe,
    max_materials: int,
    substitutions: Dict[str, str] | None = None,
) -> tuple[Batch, dict[str, float]]:
    db, catalog, inventory = resolver.db, resolver.catalog, resolver.inventory
    substitutions = substitutions or {}
    preferred_stock = {
        item.name
        for line in recipe.lines
        if line.role == "base" and (item := inventory.find_by_name(line.original_name)) is not None
    }
    solve_stock = _solve_stock(inventory, preferred_stock)

    target_base_materials: Dict[str, float] = {}
    baseline_base_materials: Dict[str, float] = {}
    fixed_base_materials: Dict[str, float] = {}
    fixed_base_reasons: Dict[str, str] = {}
    addition_lines: List[StudioRecipeLine] = []
    unresolved: List[str] = []
    banned_base_materials = set(substitutions.keys())
    required_base_materials: set[str] = set()

    for line in recipe.lines:
        match = resolver.resolve(line.original_name, provider=_recipe_line_provider(recipe, line))

        if line.role == "addition":
            if match.status == "exact_studio_material":
                studio_item = inventory.find_by_name(match.matched_studio_material or line.original_name)
                if studio_item is None:
                    unresolved.append(f"addition '{line.original_name}' matched a missing studio material")
                    continue
                addition_lines.append(
                    StudioRecipeLine(
                        name=match.matched_studio_material or line.original_name,
                        contributions=studio_item.contributions,
                        amount=line.amount,
                        role="addition",
                        derivation_reason=match.status,
                    )
                )
                continue
            if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
                studio_item = None
                if match.matched_studio_material is not None:
                    studio_item = inventory.find_by_name(match.matched_studio_material)
                if studio_item is None:
                    studio_item = solve_stock.get(match.matched_material)
                if studio_item is None:
                    unresolved.append(
                        f"addition '{line.original_name}' resolves to {match.matched_material} but is not stocked"
                    )
                    continue
                addition_lines.append(
                    StudioRecipeLine(
                        name=studio_item.name,
                        contributions=studio_item.contributions,
                        amount=_studio_material_amount_for(studio_item, match.matched_material, line.amount),
                        role="addition",
                        derivation_reason=match.status,
                    )
                )
                continue
            unresolved.append(f"addition '{line.original_name}' is not directly resolvable: {match.status}")
            continue

        if match.status == "exact_studio_material":
            studio_item = inventory.find_by_name(match.matched_studio_material or line.original_name)
            if studio_item is None:
                unresolved.append(f"base '{line.original_name}' matched a missing studio material")
                continue
            for material, fraction in studio_item.contributions.items():
                target_base_materials[material] = target_base_materials.get(material, 0.0) + (line.amount * fraction)
                baseline_material = substitutions.get(material, material)
                baseline_base_materials[baseline_material] = baseline_base_materials.get(baseline_material, 0.0) + (line.amount * fraction)
                if baseline_material != material:
                    required_base_materials.add(baseline_material)
            continue

        if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
            material = match.matched_material
            target_base_materials[material] = target_base_materials.get(material, 0.0) + line.amount
            baseline_material = substitutions.get(material, material)
            if baseline_material == material and material not in solve_stock:
                direct_substitute = _choose_unique_direct_substitute_material(catalog, material, solve_stock, banned_base_materials)
                if direct_substitute is not None:
                    baseline_material = direct_substitute
            baseline_base_materials[baseline_material] = baseline_base_materials.get(baseline_material, 0.0) + line.amount
            if baseline_material != material:
                required_base_materials.add(baseline_material)
            if material in solve_stock and material not in banned_base_materials:
                fixed_base_reasons[material] = fixed_base_reasons.get(material, match.status)
            continue

        unresolved.append(f"base '{line.original_name}' requires confirmation before resolution: {match.status}")

    if unresolved:
        raise ResolutionError("Cannot resolve source recipe:\n  - " + "\n  - ".join(unresolved))

    addition_materials = {
        material
        for line in addition_lines
        for material in line.contributions
    }
    base_materials = (
        target_base_materials.keys() | baseline_base_materials.keys()
        | required_base_materials | fixed_base_materials.keys()
    )
    available_materials = sorted(solve_stock.keys() - (addition_materials - base_materials) - banned_base_materials)

    unavailable = required_base_materials.difference(available_materials)
    if unavailable:
        raise ResolutionError(f"Swap targets are not available as studio base stock: {', '.join(sorted(unavailable))}")

    solved_base = solve_base_reformulation(
        db=db,
        target_base_materials=target_base_materials,
        fixed_base_materials=fixed_base_materials,
        available_materials=available_materials,
        max_materials=max_materials,
        targets=DEFAULT_TARGETS,
        fluxes=FLUXES_DEFAULT,
        baseline_base_materials=baseline_base_materials,
        required_materials=sorted(required_base_materials),
    )

    base_lines: List[StudioRecipeLine] = []
    for material, amount in sorted(solved_base.items()):
        studio_item = solve_stock.get(material)
        if studio_item is None:
            raise ResolutionError(f"Resolved material {material} is not stocked.")
        base_lines.append(
            StudioRecipeLine(
                name=studio_item.name,
                contributions=studio_item.contributions,
                amount=_studio_material_amount_for(studio_item, material, amount),
                role="base",
                derivation_reason=fixed_base_reasons.get(material, "umf_reformulation"),
            )
        )

    return Batch(
        name=recipe.name,
        source=recipe.source,
        provider=recipe.provider,
        lines=base_lines + addition_lines,
        mode="solve",
    ), target_base_materials
