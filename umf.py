#!/usr/bin/env python3
from __future__ import annotations

import argparse
import math
import re
from pathlib import Path
from typing import Dict, List, Tuple

from elastictabstops import Table

from constants import DEFAULT_TARGETS, FLUXES_DEFAULT, R2O_OXIDES
from db import OxideDB
from ingredient_api import IngredientResolver, ResolutionResult
from importer import import_recipe
from ontology import OntologyCatalog, SourceRecipe, StudioMaterial, StudioRecipe, StudioRecipeLine
from solver import solve_base_reformulation
from state import MaterialMappings, StudioInventory
from utils import die, normalize


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = SCRIPT_DIR / "data.csv"
DEFAULT_STATE_DIR = SCRIPT_DIR / ".umf_state"
DEFAULT_STUDIO_INVENTORY_PATH = DEFAULT_STATE_DIR / "studio_inventory.json"
DEFAULT_MAPPINGS_PATH = DEFAULT_STATE_DIR / "material_mappings.json"
DEFAULT_CATALOG_PATH = SCRIPT_DIR / "ontology_catalog.json"
DEFAULT_SOLVE_TOLERANCE = 0.25
SEGER_RO = ["MgO", "CaO", "SrO", "BaO", "ZnO"]
SEGER_R2O3 = ["Al2O3", "B2O3", "Fe2O3"]
SEGER_RO2 = ["SiO2", "TiO2"]
UNIT_ALIASES = {
    "g": "g",
    "gram": "g",
    "grams": "g",
    "oz": "oz",
    "ounce": "oz",
    "ounces": "oz",
    "lb": "lb",
    "lbs": "lb",
    "pound": "lb",
    "pounds": "lb",
    "kg": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
}


def load_context(args) -> Tuple[OxideDB, OntologyCatalog, StudioInventory, MaterialMappings]:
    db = OxideDB.load(args.db)
    catalog = OntologyCatalog.load(args.catalog)
    inventory = StudioInventory.load(args.studio_inventory)
    mappings = MaterialMappings.load(args.material_mappings)
    return db, catalog, inventory, mappings


def choose_unique_studio_material(inventory: StudioInventory, material: str):
    matches = [item for item in inventory.find_by_material(material) if item.sole_material() == normalize(material)]
    if len(matches) == 1:
        return matches[0]
    return None


def choose_unique_direct_substitute_material(
    catalog: OntologyCatalog,
    material: str,
    solve_stock: Dict[str, StudioMaterial],
) -> str | None:
    stocked = [substitute for substitute in catalog.direct_substitutes_for(material) if substitute in solve_stock]
    if len(stocked) == 1:
        return stocked[0]
    return None


def parse_inventory_contributions(
    db: OxideDB,
    material: str | None,
    contains: List[str] | None,
) -> Dict[str, float]:
    if material is not None and contains:
        die("Use either --material or --contains, not both.")
    if material is not None:
        canonical = normalize(material)
        if not db.has_material(canonical):
            die(f"Canonical material not found in DB: {canonical}")
        return {canonical: 1.0}
    if not contains:
        die("Inventory items need --material or at least one --contains MATERIAL=FRACTION entry.")

    contributions: Dict[str, float] = {}
    for raw in contains:
        if "=" not in raw:
            die(f"Invalid contribution '{raw}'. Use MATERIAL=FRACTION.")
        material_name, fraction_text = raw.split("=", 1)
        canonical = normalize(material_name)
        if not db.has_material(canonical):
            die(f"Canonical material not found in DB: {canonical}")
        try:
            fraction = float(fraction_text)
        except ValueError:
            die(f"Invalid fraction in contribution '{raw}'.")
        if fraction <= 0.0:
            die(f"Contribution fraction must be greater than zero: {raw}")
        contributions[canonical] = contributions.get(canonical, 0.0) + fraction

    if sum(contributions.values()) > 1.0 + 1e-9:
        die("Studio material contributions cannot sum to more than 1.0.")
    return contributions


def describe_studio_material(item) -> str:
    parts = [f"{material}={fraction:.6g}" for material, fraction in sorted(item.contributions.items())]
    return ", ".join(parts)


def studio_material_amount_for(item, material: str, target_amount: float) -> float:
    fraction = item.contribution_for(material)
    if fraction <= 0.0:
        die(f"Studio material {item.name} does not supply canonical material {material}.")
    return target_amount / fraction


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


def cmd_db_check(args):
    db = OxideDB.load(args.db)
    print(f"DB: {args.db}")
    print(f"  materials: {len(db.all_materials())}")
    print(f"  oxides:    {len(db.oxides)}")
    return 0


def cmd_inventory_add(args):
    db, _catalog, inventory, _mappings = load_context(args)
    contributions = parse_inventory_contributions(db, args.material, args.contains)
    inventory.add(args.studio_name, contributions=contributions, notes=args.notes or "")
    inventory.save(args.studio_inventory)
    print(f"Added studio material: {args.studio_name} -> {', '.join(f'{name}={fraction:.6g}' for name, fraction in sorted(contributions.items()))}")
    print(f"Saved: {args.studio_inventory}")
    return 0


def cmd_inventory_remove(args):
    _db, _catalog, inventory, _mappings = load_context(args)
    if not inventory.remove(args.studio_name):
        print(f"(not in studio inventory) {args.studio_name}")
        return 0
    inventory.save(args.studio_inventory)
    print(f"Removed studio material: {args.studio_name}")
    return 0


def cmd_inventory_list(args):
    _db, _catalog, inventory, _mappings = load_context(args)
    for item in sorted(inventory.items, key=lambda item: item.name.lower()):
        print(item.name)
    return 0


def cmd_inventory_inspect(args):
    _db, _catalog, inventory, _mappings = load_context(args)
    for item in sorted(inventory.items, key=lambda item: item.name.lower()):
        print(item.name)
        print(f"  contributions: {describe_studio_material(item)}")
        if item.notes:
            print(f"  notes: {item.notes}")
    return 0


def cmd_mapping_set(args):
    db, _catalog, _inventory, mappings = load_context(args)
    material = normalize(args.material)
    if not db.has_material(material):
        die(f"Canonical material not found in DB: {material}")
    mappings.set(args.source_term, material)
    mappings.save(args.material_mappings)
    print(f"Mapping set: {args.source_term} -> {material}")
    print(f"Saved: {args.material_mappings}")
    return 0


def cmd_mapping_list(args):
    _db, _catalog, _inventory, mappings = load_context(args)
    for item in sorted(mappings.items, key=lambda item: item.source_term.lower()):
        print(f"{item.source_term} -> {item.material}")
    return 0


def cmd_mapping_remove(args):
    _db, _catalog, _inventory, mappings = load_context(args)
    if not mappings.remove(args.source_term):
        print(f"(not mapped) {args.source_term}")
        return 0
    mappings.save(args.material_mappings)
    print(f"Removed mapping: {args.source_term}")
    return 0


def cmd_ingredient_resolve(args):
    db, catalog, inventory, mappings = load_context(args)
    resolver = IngredientResolver(db=db, catalog=catalog, inventory=inventory, mappings=mappings)
    for raw_name in args.ingredients:
        match = resolver.resolve(raw_name, provider=args.provider)
        print(f"{match.query}:")
        print(f"  status: {match.status}")
        if match.matched_concept:
            print(f"  concept: {match.matched_concept}")
        if match.matched_material:
            print(f"  material: {match.matched_material}")
        if match.matched_studio_material:
            print(f"  studio material: {match.matched_studio_material}")
        if match.candidate_materials:
            print(f"  candidates: {', '.join(match.candidate_materials)}")
        print(f"  reason: {match.reason}")
    return 0


def print_source_recipe(recipe: SourceRecipe) -> None:
    print(f"Imported recipe from: {recipe.source}")
    if recipe.name:
        print(f"Name: {recipe.name}")
    print(f"Provider: {recipe.provider}")
    print("\nSource recipe lines:")
    for line in recipe.lines:
        print(f"  [{line.role}] {line.original_name}: {line.amount:.6g}")


def load_source_recipe(source: Path | str) -> SourceRecipe:
    path = Path(source)
    if path.suffix.lower() == ".json":
        return SourceRecipe.load(path)
    return import_recipe(str(path))


def parse_substitutions(
    db: OxideDB,
    catalog: OntologyCatalog,
    mappings: MaterialMappings,
    substitutions: List[str] | None,
) -> Dict[str, str]:
    if not substitutions:
        return {}

    resolver = IngredientResolver(db=db, catalog=catalog, inventory=StudioInventory(), mappings=mappings)
    parsed: Dict[str, str] = {}
    for raw in substitutions:
        if "=" not in raw:
            die(f"Invalid substitution '{raw}'. Use FROM=TO.")
        left_raw, right_raw = raw.split("=", 1)
        left = resolver.resolve(left_raw, provider="generic")
        right = resolver.resolve(right_raw, provider="generic")
        if left.matched_material is None:
            die(f"Substitution source does not resolve to a canonical material: {left_raw}")
        if right.matched_material is None:
            die(f"Substitution target does not resolve to a canonical material: {right_raw}")
        parsed[left.matched_material] = right.matched_material
    return parsed


def normalize_unit(unit: str) -> str:
    key = unit.strip().lower()
    if key not in UNIT_ALIASES:
        die(f"Unsupported batch unit: {unit}")
    return UNIT_ALIASES[key]


def parse_batch_quantity(raw: str | None) -> Tuple[float | None, str | None]:
    if raw is None:
        return None, None
    text = raw.strip()
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*([A-Za-z]+)", text)
    if match is None:
        die(f"Invalid batch quantity '{raw}'. Use forms like 100g, 100 oz, 2lb, or 1.5kg.")
    amount = float(match.group(1))
    if amount <= 0:
        die("Batch quantity must be greater than zero.")
    unit = normalize_unit(match.group(2))
    return amount, unit


def parse_scale_target(raw: str | None) -> Tuple[str | None, float | None, str | None]:
    if raw is None:
        return None, None, None
    if "=" not in raw:
        die(f"Invalid scale target '{raw}'. Use NAME=100g.")
    name, quantity = raw.rsplit("=", 1)
    target_name = normalize(name)
    if not target_name:
        die(f"Invalid scale target '{raw}'. Ingredient name cannot be empty.")
    amount, unit = parse_batch_quantity(quantity)
    return target_name, amount, unit


def scale_recipe_lines(
    studio_recipe: StudioRecipe,
    batch_amount: float | None,
    scale_target_name: str | None = None,
    scale_target_amount: float | None = None,
) -> List[Tuple[StudioRecipeLine, float]]:
    if batch_amount is not None and scale_target_name is not None:
        die("Use either --batch or --scale-on, not both.")

    if scale_target_name is not None:
        target_matches = [line for line in studio_recipe.lines if normalize(line.name) == normalize(scale_target_name)]
        if not target_matches:
            die(f"Scale target not found in studio recipe: {scale_target_name}")
        if len(target_matches) > 1:
            die(f"Scale target is ambiguous in studio recipe: {scale_target_name}")
        current_amount = target_matches[0].amount
        if current_amount <= 0.0:
            die(f"Scale target has non-positive amount: {scale_target_name}")
        scale = (scale_target_amount or 0.0) / current_amount
        return [(line, line.amount * scale) for line in studio_recipe.lines]

    if batch_amount is None:
        return [(line, line.amount) for line in studio_recipe.lines]

    total_parts = sum(line.amount for line in studio_recipe.lines)
    if total_parts <= 0:
        die("Cannot scale an empty recipe.")
    scale = batch_amount / total_parts
    return [(line, line.amount * scale) for line in studio_recipe.lines]


def recipe_materials(studio_recipe: StudioRecipe, role: str = "base") -> Dict[str, float]:
    materials: Dict[str, float] = {}
    for line in studio_recipe.lines:
        if line.role != role:
            continue
        for material, fraction in line.contributions.items():
            materials[material] = materials.get(material, 0.0) + (line.amount * fraction)
    return materials


def umf_table_rows(db: OxideDB, recipe_db_names: Dict[str, float]) -> Tuple[List[Tuple[str, float, float]], float]:
    moles = db.oxide_moles_from_recipe(recipe_db_names)
    umf, flux_moles = db.umf_from_moles(moles, FLUXES_DEFAULT)
    oxide_order = list(FLUXES_DEFAULT) + [ox for ox in db.oxides if ox not in FLUXES_DEFAULT]
    rows: List[Tuple[str, float, float]] = []
    for oxide in oxide_order:
        if oxide in moles or oxide in umf:
            rows.append((oxide, float(moles.get(oxide, 0.0)), float(umf.get(oxide, 0.0))))
    return rows, flux_moles


def seger_group_sums(umf: Dict[str, float]) -> Dict[str, float]:
    return {
        "RO": sum(umf.get(oxide, 0.0) for oxide in SEGER_RO),
        "R2O": sum(umf.get(oxide, 0.0) for oxide in R2O_OXIDES),
        "R2O3": sum(umf.get(oxide, 0.0) for oxide in SEGER_R2O3),
        "RO2": sum(umf.get(oxide, 0.0) for oxide in SEGER_RO2),
    }


def safe_div(numerator: float, denominator: float) -> float:
    if abs(denominator) <= 1e-12:
        return float("nan")
    return numerator / denominator


def print_text_table(headers: List[str], rows: List[List[str]]) -> None:
    print(Table([headers] + rows).to_spaces())


def print_flux_ratios(rows: List[Tuple[str, float, float]]) -> None:
    umf = {oxide: value for oxide, _moles, value in rows}
    groups = seger_group_sums(umf)
    flux_total = groups["RO"] + groups["R2O"]

    print("\nSeger groups:")
    print_text_table(
        ["group", "value"],
        [
            ["RO", f"{groups['RO']:.6f}"],
            ["R2O", f"{groups['R2O']:.6f}"],
            ["R2O3", f"{groups['R2O3']:.6f}"],
            ["RO2", f"{groups['RO2']:.6f}"],
            ["Flux", f"{flux_total:.6f}"],
        ],
    )

    print("\nFlux ratios:")
    print_text_table(
        ["ratio", "value"],
        [
            ["RO/R2O", f"{safe_div(groups['RO'], groups['R2O']):.6f}"],
            ["(RO+R2O)/R2O3", f"{safe_div(flux_total, groups['R2O3']):.6f}"],
            ["RO2/R2O3", f"{safe_div(groups['RO2'], groups['R2O3']):.6f}"],
            ["RO2/(RO+R2O)", f"{safe_div(groups['RO2'], flux_total):.6f}"],
        ],
    )


def print_umf_table(db: OxideDB, studio_recipe: StudioRecipe) -> None:
    base_recipe = recipe_materials(studio_recipe, role="base")
    if not base_recipe:
        return
    rows, flux_moles = umf_table_rows(db, base_recipe)
    print("\nBase UMF (additions excluded):")
    print_text_table(
        ["oxide", "moles", "umf"],
        [[oxide, f"{moles:.6f}", f"{umf:.6f}"] for oxide, moles, umf in rows] + [["FluxTotal", f"{flux_moles:.6f}", ""]],
    )
    print_flux_ratios(rows)


def source_recipe_materials(
    db: OxideDB,
    catalog: OntologyCatalog,
    mappings: MaterialMappings,
    recipe: SourceRecipe,
) -> Tuple[Dict[str, float], List[str]]:
    resolver = IngredientResolver(db=db, catalog=catalog, inventory=StudioInventory(), mappings=mappings)
    materials: Dict[str, float] = {}
    unresolved: List[str] = []

    for line in recipe.lines:
        match = resolver.resolve(line.original_name, provider=recipe.provider)
        if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
            materials[match.matched_material] = materials.get(match.matched_material, 0.0) + line.amount
            continue
        unresolved.append(f"[{line.role}] {line.original_name}: {match.status}")

    return materials, unresolved


def print_source_umf_table(
    db: OxideDB,
    catalog: OntologyCatalog,
    mappings: MaterialMappings,
    recipe: SourceRecipe,
) -> None:
    materials, unresolved = source_recipe_materials(db, catalog, mappings, recipe)
    if unresolved:
        die("Cannot compute source UMF:\n  - " + "\n  - ".join(unresolved))
    rows, flux_moles = umf_table_rows(db, materials)
    print("\nSource UMF:")
    print_text_table(
        ["oxide", "moles", "umf"],
        [[oxide, f"{moles:.6f}", f"{umf:.6f}"] for oxide, moles, umf in rows] + [["FluxTotal", f"{flux_moles:.6f}", ""]],
    )
    print_flux_ratios(rows)


def cmd_import_recipe(args):
    db, catalog, inventory, mappings = load_context(args)
    resolver = IngredientResolver(db=db, catalog=catalog, inventory=inventory, mappings=mappings)
    recipe = import_recipe(args.source)
    print_source_recipe(recipe)
    print("\nResolution analysis:")
    for line in recipe.lines:
        match = resolver.resolve(line.original_name, provider=recipe.provider)
        print(f"  [{line.role}] {line.original_name}: {line.amount:.6g}")
        print(f"    {describe_resolution(match)}")
    if args.save_recipe is not None:
        recipe.save(args.save_recipe)
        print(f"\nSaved source recipe: {args.save_recipe}")
    return 0


def render_source_recipe_to_studio(
    db: OxideDB,
    catalog: OntologyCatalog,
    inventory: StudioInventory,
    mappings: MaterialMappings,
    recipe: SourceRecipe,
    substitutions: Dict[str, str] | None = None,
) -> StudioRecipe:
    resolver = IngredientResolver(db=db, catalog=catalog, inventory=inventory, mappings=mappings)
    substitutions = substitutions or {}

    rendered_lines: List[StudioRecipeLine] = []
    unresolved: List[str] = []

    for line in recipe.lines:
        match = resolver.resolve(line.original_name, provider=recipe.provider)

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
                studio_item = choose_unique_studio_material(inventory, match.matched_material)
                if studio_item is None:
                    unresolved.append(
                        f"addition '{line.original_name}' resolves to {match.matched_material} but has no unique studio material"
                    )
                    continue
                rendered_lines.append(
                    StudioRecipeLine(
                        name=studio_item.name,
                        contributions=studio_item.contributions,
                        amount=studio_material_amount_for(studio_item, match.matched_material, line.amount),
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
            rendered_lines.append(
                StudioRecipeLine(
                    name=match.matched_studio_material or line.original_name,
                    contributions=studio_item.contributions,
                    amount=line.amount,
                    role="base",
                    derivation_reason=match.status,
                )
            )
            continue

        if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
            material = substitutions.get(match.matched_material, match.matched_material)
            studio_item = choose_unique_studio_material(inventory, material)
            if studio_item is not None:
                rendered_lines.append(
                    StudioRecipeLine(
                        name=studio_item.name,
                        contributions=studio_item.contributions,
                        amount=studio_material_amount_for(studio_item, material, line.amount),
                        role="base",
                        derivation_reason=(
                            f"forced_substitution:{match.matched_material}"
                            if material != match.matched_material
                            else match.status
                        ),
                    )
                )
                continue

            for substitute_material in catalog.direct_substitutes_for(material):
                studio_substitute = choose_unique_studio_material(inventory, substitute_material)
                if studio_substitute is not None:
                    rendered_lines.append(
                        StudioRecipeLine(
                            name=studio_substitute.name,
                            contributions=studio_substitute.contributions,
                            amount=studio_material_amount_for(studio_substitute, substitute_material, line.amount),
                            role="base",
                            derivation_reason=f"direct_substitution:{material}",
                        )
                    )
                    break
            else:
                unresolved.append(
                    f"base '{line.original_name}' resolves to {material} but has no direct studio material or substitution"
                )
            continue

        unresolved.append(f"base '{line.original_name}' requires confirmation before resolution: {match.status}")

    if unresolved:
        die("Cannot resolve source recipe:\n  - " + "\n  - ".join(unresolved))

    return StudioRecipe(
        name=recipe.name,
        source=recipe.source,
        provider=recipe.provider,
        lines=rendered_lines,
    )


def solve_source_recipe_to_studio(
    db: OxideDB,
    catalog: OntologyCatalog,
    inventory: StudioInventory,
    mappings: MaterialMappings,
    recipe: SourceRecipe,
    max_materials: int,
    substitutions: Dict[str, str] | None = None,
    tolerance: float = DEFAULT_SOLVE_TOLERANCE,
) -> StudioRecipe:
    studio_recipe, _ = solve_with_umf_comparison(
        db, catalog, inventory, mappings, recipe, max_materials, substitutions, tolerance
    )
    return studio_recipe


def solve_with_umf_comparison(
    db: OxideDB,
    catalog: OntologyCatalog,
    inventory: StudioInventory,
    mappings: MaterialMappings,
    recipe: SourceRecipe,
    max_materials: int,
    substitutions: Dict[str, str] | None = None,
    tolerance: float = DEFAULT_SOLVE_TOLERANCE,
) -> Tuple[StudioRecipe, str]:
    if not math.isfinite(tolerance) or tolerance < 0.0:
        die("Solve tolerance must be a finite, non-negative number.")

    resolver = IngredientResolver(db=db, catalog=catalog, inventory=inventory, mappings=mappings)
    substitutions = substitutions or {}
    preferred_stock = {
        item.name
        for line in recipe.lines
        if line.role == "base" and (item := inventory.find_by_name(line.original_name)) is not None
    }
    solve_stock: Dict[str, StudioMaterial] = {}
    for item in sorted(
        inventory.items,
        key=lambda item: (item.name not in preferred_stock, item.contributions.get(item.sole_material()) != 1.0, item.name),
    ):
        material = item.sole_material()
        if material is not None and item.supplies_material(material):
            solve_stock.setdefault(material, item)

    target_base_materials: Dict[str, float] = {}
    baseline_base_materials: Dict[str, float] = {}
    fixed_base_materials: Dict[str, float] = {}
    fixed_base_reasons: Dict[str, str] = {}
    addition_lines: List[StudioRecipeLine] = []
    unresolved: List[str] = []
    banned_base_materials = set(substitutions.keys())
    required_base_materials: set[str] = set()

    for line in recipe.lines:
        match = resolver.resolve(line.original_name, provider=recipe.provider)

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
                        amount=studio_material_amount_for(studio_item, match.matched_material, line.amount),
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
            if any(material in substitutions for material in studio_item.contributions):
                continue
            continue

        if match.status in {"exact_material", "material_synonym", "mapped_material", "concept_material"} and match.matched_material is not None:
            material = match.matched_material
            target_base_materials[material] = target_base_materials.get(material, 0.0) + line.amount
            baseline_material = substitutions.get(material, material)
            if baseline_material == material and material not in solve_stock:
                direct_substitute = choose_unique_direct_substitute_material(catalog, material, solve_stock)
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
        die("Cannot resolve source recipe:\n  - " + "\n  - ".join(unresolved))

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
            die(f"Resolved material {material} is not stocked.")
        base_lines.append(
            StudioRecipeLine(
                name=studio_item.name,
                contributions=studio_item.contributions,
                amount=studio_material_amount_for(studio_item, material, amount),
                role="base",
                derivation_reason=fixed_base_reasons.get(material, "umf_reformulation"),
            )
        )

    studio_recipe = StudioRecipe(
        name=recipe.name,
        source=recipe.source,
        provider=recipe.provider,
        lines=base_lines + addition_lines,
    )
    comparison = format_solve_umf_comparison(db, target_base_materials, recipe_materials(studio_recipe), tolerance)
    return studio_recipe, comparison


def format_solve_umf_comparison(
    db: OxideDB, source: Dict[str, float], result: Dict[str, float], tolerance: float
) -> str:
    heading = "Base UMF comparison (additions excluded):"
    if not source:
        return f"{heading}\nNo base ingredients to compare."

    source_umf, _ = db.umf_from_moles(db.oxide_moles_from_recipe(source), FLUXES_DEFAULT)
    result_umf, _ = db.umf_from_moles(db.oxide_moles_from_recipe(result), FLUXES_DEFAULT)
    source_umf["R2O"] = sum(source_umf.get(oxide, 0.0) for oxide in R2O_OXIDES)
    result_umf["R2O"] = sum(result_umf.get(oxide, 0.0) for oxide in R2O_OXIDES)

    rows = [["oxide", "source UMF", "result UMF", "abs. error", "limit"]]
    outside_tolerance = []
    for oxide in sorted(source_umf.keys() | result_umf.keys()):
        source_value = source_umf.get(oxide, 0.0)
        result_value = result_umf.get(oxide, 0.0)
        error = abs(source_value - result_value)
        limit = tolerance * max(1.0, abs(source_value))
        if error > limit + 1e-9:
            outside_tolerance.append(oxide)
        rows.append([oxide, f"{source_value:.6f}", f"{result_value:.6f}", f"{error:.6f}", f"{limit:.6f}"])
    comparison = f"{heading}\n{Table(rows).to_spaces()}"
    if outside_tolerance:
        die(f"Solved base UMF is out of tolerance for {', '.join(outside_tolerance)}.\n{comparison}")
    return comparison


def print_studio_recipe(
    studio_recipe: StudioRecipe,
    heading: str,
    batch_amount: float | None = None,
    batch_unit: str | None = None,
    scale_target_name: str | None = None,
    scale_target_amount: float | None = None,
    scale_target_unit: str | None = None,
) -> None:
    print(f"{heading}: {studio_recipe.source}")
    if studio_recipe.name:
        print(f"Name: {studio_recipe.name}")
    if batch_amount is not None and batch_unit is not None:
        print(f"Batch: {batch_amount:.6g} {batch_unit} total")
    if scale_target_name is not None and scale_target_amount is not None and scale_target_unit is not None:
        print(f"Scaled on: {scale_target_name}={scale_target_amount:.6g} {scale_target_unit}")
    print("\nStudio recipe:")
    scaled_lines = scale_recipe_lines(
        studio_recipe,
        batch_amount,
        scale_target_name=scale_target_name,
        scale_target_amount=scale_target_amount,
    )
    role_order = {"base": 0, "addition": 1}
    suffix = batch_unit or scale_target_unit or "parts"
    rows = []
    for line, display_amount in sorted(
        scaled_lines,
        key=lambda pair: (role_order.get(pair[0].role, 99), pair[0].name.lower(), pair[0].name),
    ):
        material_desc = ", ".join(f"{material}={fraction:.6g}" for material, fraction in sorted(line.contributions.items()))
        rows.append([line.role, line.name, f"{display_amount:.2f}", suffix, material_desc, line.derivation_reason])
    print_text_table(["role", "name", "amount", "unit", "contributions", "reason"], rows)


def cmd_recipe_render(args):
    db, catalog, inventory, mappings = load_context(args)
    recipe = load_source_recipe(args.source_recipe)
    substitutions = parse_substitutions(db, catalog, mappings, args.substitute)
    studio_recipe = render_source_recipe_to_studio(
        db=db,
        catalog=catalog,
        inventory=inventory,
        mappings=mappings,
        recipe=recipe,
        substitutions=substitutions,
    )
    batch_amount, batch_unit = parse_batch_quantity(args.batch)
    scale_target_name, scale_target_amount, scale_target_unit = parse_scale_target(args.scale_on)
    print_studio_recipe(
        studio_recipe,
        "Rendered studio recipe from",
        batch_amount=batch_amount,
        batch_unit=batch_unit,
        scale_target_name=scale_target_name,
        scale_target_amount=scale_target_amount,
        scale_target_unit=scale_target_unit,
    )
    if args.show_umf:
        print_umf_table(db, studio_recipe)
    return 0


def cmd_recipe_inspect(args):
    db, catalog, _inventory, mappings = load_context(args)
    recipe = load_source_recipe(args.source_recipe)
    print_source_recipe(recipe)
    resolver = IngredientResolver(db=db, catalog=catalog, inventory=StudioInventory(), mappings=mappings)
    print("\nResolution analysis:")
    for line in recipe.lines:
        match = resolver.resolve(line.original_name, provider=recipe.provider)
        print(f"  [{line.role}] {line.original_name}: {line.amount:.6g}")
        print(f"    {describe_resolution(match)}")
    if args.show_umf:
        print_source_umf_table(db, catalog, mappings, recipe)
    return 0


def cmd_recipe_solve(args):
    db, catalog, inventory, mappings = load_context(args)
    recipe = load_source_recipe(args.source_recipe)
    substitutions = parse_substitutions(db, catalog, mappings, args.substitute)
    studio_recipe, comparison = solve_with_umf_comparison(
        db=db,
        catalog=catalog,
        inventory=inventory,
        mappings=mappings,
        recipe=recipe,
        max_materials=args.max_materials,
        substitutions=substitutions,
        tolerance=args.tolerance,
    )
    batch_amount, batch_unit = parse_batch_quantity(args.batch)
    scale_target_name, scale_target_amount, scale_target_unit = parse_scale_target(args.scale_on)
    print_studio_recipe(
        studio_recipe,
        "Solved studio recipe from",
        batch_amount=batch_amount,
        batch_unit=batch_unit,
        scale_target_name=scale_target_name,
        scale_target_amount=scale_target_amount,
        scale_target_unit=scale_target_unit,
    )
    print(f"\n{comparison}")
    if args.show_umf:
        print_umf_table(db, studio_recipe)
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="umf", add_help=True)
    p.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    p.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    p.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    p.add_argument("--studio-inventory", type=Path, default=None)
    p.add_argument("--material-mappings", type=Path, default=None)

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("db-check")
    sp.set_defaults(func=cmd_db_check)

    sp = sub.add_parser("inventory", help="Manage studio inventory.")
    sub2 = sp.add_subparsers(dest="inventory_cmd", required=True)
    sp2 = sub2.add_parser("add")
    sp2.add_argument("studio_name")
    sp2.add_argument("--material")
    sp2.add_argument("--contains", action="append", default=None)
    sp2.add_argument("--notes", default="")
    sp2.set_defaults(func=cmd_inventory_add)
    sp2 = sub2.add_parser("remove")
    sp2.add_argument("studio_name")
    sp2.set_defaults(func=cmd_inventory_remove)
    sp2 = sub2.add_parser("list")
    sp2.set_defaults(func=cmd_inventory_list)
    sp2 = sub2.add_parser("inspect")
    sp2.set_defaults(func=cmd_inventory_inspect)

    sp = sub.add_parser("mapping", help="Manage confirmed source-term material mappings.")
    sub2 = sp.add_subparsers(dest="mapping_cmd", required=True)
    sp2 = sub2.add_parser("set")
    sp2.add_argument("source_term")
    sp2.add_argument("material")
    sp2.set_defaults(func=cmd_mapping_set)
    sp2 = sub2.add_parser("list")
    sp2.set_defaults(func=cmd_mapping_list)
    sp2 = sub2.add_parser("remove")
    sp2.add_argument("source_term")
    sp2.set_defaults(func=cmd_mapping_remove)

    sp = sub.add_parser("ingredient", help="Ingredient lookup and resolution helpers.")
    sub2 = sp.add_subparsers(dest="ingredient_cmd", required=True)
    sp2 = sub2.add_parser("resolve")
    sp2.add_argument("ingredients", nargs="+")
    sp2.add_argument("--provider", choices=["generic", "digitalfire", "glazy"], default="generic")
    sp2.set_defaults(func=cmd_ingredient_resolve)

    sp = sub.add_parser("import-recipe", help="Import a source recipe from a URL or file.")
    sp.add_argument("source")
    sp.add_argument("--save-recipe", type=Path, default=None)
    sp.set_defaults(func=cmd_import_recipe)

    sp = sub.add_parser("recipe", help="Source/studio recipe operations.")
    sub2 = sp.add_subparsers(dest="recipe_cmd", required=True)
    sp2 = sub2.add_parser("inspect")
    sp2.add_argument("source_recipe", type=Path)
    sp2.add_argument("--show-umf", action="store_true")
    sp2.set_defaults(func=cmd_recipe_inspect)
    sp2 = sub2.add_parser("render")
    sp2.add_argument("source_recipe", type=Path)
    sp2.add_argument("--show-umf", action="store_true")
    sp2.add_argument("--substitute", action="append", default=None)
    sp2.add_argument("--batch", default=None)
    sp2.add_argument("--scale-on", default=None)
    sp2.set_defaults(func=cmd_recipe_render)
    sp2 = sub2.add_parser("solve")
    sp2.add_argument("source_recipe", type=Path)
    sp2.add_argument("--max-materials", type=int, default=6)
    sp2.add_argument(
        "--tolerance", type=float, default=DEFAULT_SOLVE_TOLERANCE,
        help="Base UMF error limit per oxide or R2O: this value times max(1, source UMF) (default: %(default)s).",
    )
    sp2.add_argument("--show-umf", action="store_true")
    sp2.add_argument("--substitute", action="append", default=None)
    sp2.add_argument("--batch", default=None)
    sp2.add_argument("--scale-on", default=None)
    sp2.set_defaults(func=cmd_recipe_solve)

    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    state_dir: Path = args.state_dir
    args.studio_inventory = args.studio_inventory or (state_dir / "studio_inventory.json")
    args.material_mappings = args.material_mappings or (state_dir / "material_mappings.json")
    state_dir.mkdir(parents=True, exist_ok=True)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
