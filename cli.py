from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import sys
import uuid
from pathlib import Path

from batch import WEIGHT_MODES, oxide_order, umf_table_rows
from blends import biaxial_blend, line_blend, triaxial_blend
from constants import DEFAULT_POWDER_DENSITY, FLUXES_DEFAULT
from errors import UmfError, ValidationError
from formatting import (
    describe_studio_material,
    format_aliases,
    format_batch,
    format_batch_csv,
    format_blend,
    format_blend_csv,
    format_custom_material,
    format_inspection,
    format_library,
    format_oxide_analysis_table,
    format_recipe_comparison,
    format_studio,
    format_umf_comparison,
    format_umf_table,
)
from recipe import Recipe
from studio import DEFAULT_SOLVE_TOLERANCE, Studio
from utils import ensure_parent


def _write_csv(path: Path, text: str, sources: list[str]) -> str:
    try:
        for source in map(Path, sources):
            if path.resolve() == source.resolve() or (path.exists() and source.exists() and path.samefile(source)):
                raise ValidationError(f"Refusing to overwrite input recipe with CSV: {path}")
        ensure_parent(path)
        target = path.resolve()
        temporary = target.with_name(f".csv-{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(text, encoding="utf-8", newline="")
            if target.is_file():
                shutil.copymode(target, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"Cannot write CSV to {path}: {exc}") from exc
    return f"Saved CSV: {path}"


def _add(studio: Studio, args: argparse.Namespace) -> None:
    item = studio.add_material(args.studio_name, material=args.material, contains=args.contains, notes=args.notes)
    print(f"Added studio material: {item.name} -> {describe_studio_material(item)}")


def _remove(studio: Studio, args: argparse.Namespace) -> None:
    if studio.remove_material(args.studio_name):
        print(f"Removed studio material: {args.studio_name}")
    else:
        print(f"(not in studio inventory) {args.studio_name}")


def _price(studio: Studio, args: argparse.Namespace) -> None:
    item = studio.set_price(args.studio_name, args.price)
    print(f"Price set for studio material: {item.name}")


def _alias(studio: Studio, args: argparse.Namespace) -> None:
    if args.remove is not None:
        if args.source_term is not None or args.material is not None:
            raise ValidationError("Use either 'alias SOURCE_TERM MATERIAL' or 'alias --remove SOURCE_TERM'.")
        if studio.remove_alias(args.remove):
            print(f"Removed alias: {args.remove}")
        else:
            print(f"(not aliased) {args.remove}")
    elif args.source_term is None:
        print(format_aliases(studio.mappings))
    elif args.material is None:
        raise ValidationError("Setting an alias requires both SOURCE_TERM and MATERIAL.")
    else:
        studio.set_alias(args.source_term, args.material)
        print(f"Alias set: {args.source_term} -> {args.material}")


def _list(studio: Studio, _args: argparse.Namespace) -> None:
    print(format_studio(studio))


def _check(studio: Studio, _args: argparse.Namespace) -> None:
    print("Oxide DB:")
    print(f"  materials: {len(studio.db.all_materials())}")
    print(f"  oxides:    {len(studio.db.oxides)}")
    print(f"Studio: {studio.state_dir}")
    print(f"  stocked:   {len(studio.inventory.items)}")
    print(f"  aliases:   {len(studio.mappings.items)}")
    print(f"  custom analyses: {len(studio.list_custom_materials())}")


def _parse_custom_oxide_flags(values: list[str]) -> dict[str, float]:
    oxides = {}
    for raw in values:
        name, sep, value = raw.partition("=")
        key = name.strip().casefold()
        if not sep or not key or not value.strip():
            raise ValidationError(f"Invalid oxide '{raw}'. Use --oxide OXIDE=WT%.")
        if key in oxides:
            raise ValidationError(f"Duplicate oxide: {name.strip()}")
        try:
            oxides[key] = float(value)
        except ValueError as exc:
            raise ValidationError(f"Invalid weight percentage for {name.strip()}: {value}") from exc
    return oxides


def _unique_analysis_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    seen = set()
    for name, value in pairs:
        key = name.strip().casefold()
        if key in seen:
            raise ValidationError(f"Duplicate JSON key: {name}")
        seen.add(key)
        fields[name] = value
    return fields


def _read_custom_analysis(path: Path) -> dict:
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_analysis_keys)
            if not isinstance(data, dict) or "oxides" not in data or data.keys() - {"oxides", "loi", "notes"}:
                raise ValidationError("Expected a JSON object with oxides and optional loi and notes.")
            return data
        if path.suffix.lower() == ".csv":
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = csv.reader(stream, strict=True)
                header = next(rows, [])
                if [value.strip().lower() for value in header] != ["oxide", "wt_percent"]:
                    raise ValidationError("Expected CSV columns oxide,wt_percent.")
                values = {}
                for row in rows:
                    if not row:
                        continue
                    if len(row) != 2:
                        raise ValidationError(f"Expected an oxide and weight percentage on CSV line {rows.line_num}.")
                    name, value = row
                    key = name.strip().casefold()
                    if key in values:
                        raise ValidationError(f"Duplicate oxide: {name.strip()}")
                    values[key] = value
                loi = values.pop("loi", None)
                return {"oxides": values, "loi": loi}
        raise ValidationError("Analysis file must be JSON or CSV.")
    except (OSError, ValueError, csv.Error, ValidationError) as exc:
        raise ValidationError(f"Cannot read custom analysis at {path}: {exc}") from exc


def _material_add(studio: Studio, args: argparse.Namespace) -> None:
    analysis = _read_custom_analysis(args.file) if args.file else {"oxides": _parse_custom_oxide_flags(args.oxide)}
    if args.loi is not None:
        analysis["loi"] = args.loi
    if args.notes is not None:
        analysis["notes"] = args.notes
    item = studio.add_custom_material(args.name, **analysis)
    print(f"Added custom material: {item.name}")


def _material_list(studio: Studio, _args: argparse.Namespace) -> None:
    print("Custom materials:")
    for name in [item.name for item in studio.list_custom_materials()] or ["(none)"]:
        print(f"  {name}")


def _material_show(studio: Studio, args: argparse.Namespace) -> None:
    item = studio.get_custom_material(args.name)
    if item is None:
        raise ValidationError(f"Custom material not found: {args.name}")
    print(format_custom_material(item, studio.db.material_loi(item.name)))


def _material_remove(studio: Studio, args: argparse.Namespace) -> None:
    if studio.remove_custom_material(args.name):
        print(f"Removed custom material: {args.name}")
    else:
        print(f"(not a custom material) {args.name}")


def _add_material_commands(commands: argparse.ArgumentParser) -> None:
    actions = commands.add_subparsers(required=True)
    add = actions.add_parser("add", help="Save a custom material oxide analysis.")
    add.add_argument("name")
    source = add.add_mutually_exclusive_group(required=True)
    source.add_argument("--oxide", action="append", metavar="OXIDE=WT%", help="Set an oxide weight percentage (repeatable).")
    source.add_argument("--file", "--from-file", type=Path, metavar="PATH", help="Import a JSON or CSV analysis.")
    add.add_argument("--loi", type=float, help="Set the loss on ignition percentage.")
    add.add_argument("--notes", help="Set notes about this analysis.")
    add.set_defaults(func=_material_add)

    actions.add_parser("list", help="List custom analyses.").set_defaults(func=_material_list)
    show = actions.add_parser("show", help="Show a custom analysis.")
    show.add_argument("name")
    show.set_defaults(func=_material_show)
    remove = actions.add_parser("remove", help="Remove a custom analysis.")
    remove.add_argument("name")
    remove.set_defaults(func=_material_remove)


def _inspect(studio: Studio, args: argparse.Namespace) -> None:
    inspection = studio.inspect(args.source)
    if args.save is not None:
        inspection.recipe.save(args.save)
    print(format_inspection(inspection))
    if args.save is not None:
        print(f"\nSaved source recipe: {args.save}")
    if args.analysis:
        analysis, metrics = studio.source_analysis_summary(inspection.recipe)
        print("\n" + format_oxide_analysis_table(analysis, metrics))
    elif args.umf:
        rows, flux_moles, metrics = studio.source_umf_summary(inspection.recipe)
        if rows is not None and flux_moles is not None:
            print("\n" + format_umf_table("Source UMF (additions excluded):", rows, flux_moles, metrics))


def _compare(studio: Studio, args: argparse.Namespace) -> None:
    recipes = [Recipe.load(source) for source in (args.recipe_a, args.recipe_b, *args.more_recipes)]
    summaries = [(recipe, *studio.source_analysis_summary(recipe)) for recipe in recipes]
    print(format_recipe_comparison(summaries, oxide_order(studio.db), include_analysis=args.analysis))


def _batch(studio: Studio, args: argparse.Namespace) -> None:
    batch = studio.make_batch(
        args.source, strict=args.strict, swaps=args.swap, weight=args.weight, anchor=args.anchor,
        max_materials=args.max_materials, tolerance=args.tolerance, weight_mode=args.weight_mode,
        water=args.water, sg=args.sg, powder_density=args.powder_density,
    )
    output = [format_batch(batch, inventory=studio.inventory, show_cost=args.cost)]
    if batch.umf_comparison is not None and (not args.strict or args.umf):
        output.append(format_umf_comparison(batch.umf_comparison))
    if args.umf and (materials := batch.materials()):
        rows, flux_moles = umf_table_rows(studio.db, materials)
        output.append(format_umf_table("Base UMF (additions excluded):", rows, flux_moles, batch.umf_metrics(studio.db)))
    if args.csv is not None:
        output.append(_write_csv(args.csv, format_batch_csv(batch), [args.source]))
    print("\n\n".join(output))


def _blend(studio: Studio, args: argparse.Namespace) -> None:
    if args.blend_type == "line":
        points = line_blend(args.recipe_a, args.recipe_b, steps=args.steps, studio=studio, include_umf=args.umf)
    elif args.blend_type == "triaxial":
        points = triaxial_blend(
            args.recipe_a, args.recipe_b, args.recipe_c, steps=args.steps, studio=studio, include_umf=args.umf,
        )
    else:
        points = biaxial_blend(
            args.recipe_a, args.recipe_b, args.recipe_c, args.recipe_d,
            rows=args.rows, cols=args.cols, studio=studio, include_umf=args.umf,
        )
    output = [format_blend(points)]
    if args.csv is not None:
        sources = [getattr(args, name) for name in ("recipe_a", "recipe_b", "recipe_c", "recipe_d") if hasattr(args, name)]
        output.append(_write_csv(args.csv, format_blend_csv(points), sources))
    print("\n\n".join(output))


def _library_save(studio: Studio, args: argparse.Namespace) -> None:
    recipe = Recipe.load(args.source)
    for field in ("cone", "atmosphere", "surface", "transparency", "notes"):
        if (value := getattr(args, field)) is not None:
            setattr(recipe, field, value)
    for tag in args.tag:
        if tag not in recipe.tags:
            recipe.tags.append(tag)
    saved = studio.library.save(recipe, name=args.name)
    print(f"Saved library recipe: {saved.name}")


def _library_list(studio: Studio, _args: argparse.Namespace) -> None:
    print(format_library(studio.library.list()))


def _library_show(studio: Studio, args: argparse.Namespace) -> None:
    recipe = studio.library.get(args.name)
    inspection = studio.inspect(recipe)
    if args.umf:
        inspection.source_umf_rows, inspection.source_flux_moles, inspection.source_metrics = (
            studio.source_umf_summary(recipe, allow_flux_free=True)
        )
    print(format_inspection(inspection))


def _library_search(studio: Studio, args: argparse.Namespace) -> None:
    recipes = studio.library.search(
        cone=args.cone, atmosphere=args.atmosphere, tag=args.tag, material=args.material, stull=args.stull,
        min_coe=args.min_coe, max_coe=args.max_coe, min_ratio=args.min_ratio, max_ratio=args.max_ratio,
    )
    print(format_library(recipes) if recipes else "(no matching recipes)")


def _library_remove(studio: Studio, args: argparse.Namespace) -> None:
    if studio.library.remove(args.name):
        print(f"Removed library recipe: {args.name}")
    else:
        print(f"(not in recipe library) {args.name}")


def _add_library_commands(commands: argparse.ArgumentParser) -> None:
    actions = commands.add_subparsers(required=True)
    save = actions.add_parser("save", help="Save from a recipe file or URL.")
    save.add_argument("source")
    save.add_argument("--name")
    save.add_argument("--cone")
    save.add_argument("--atmosphere")
    save.add_argument("--surface")
    save.add_argument("--transparency")
    save.add_argument("--tag", action="append", default=[], help="Add a tag (repeatable).")
    save.add_argument("--notes")
    save.set_defaults(func=_library_save)

    actions.add_parser("list", help="List saved recipes.").set_defaults(func=_library_list)
    show = actions.add_parser("show", help="Inspect a saved recipe.")
    show.add_argument("name")
    show.add_argument("--umf", action="store_true", help="Show dry-base UMF and glaze metrics.")
    show.set_defaults(func=_library_show)

    search = actions.add_parser("search", help="Filter recipes by firing metadata, materials, or base chemistry.")
    search.add_argument("--cone")
    search.add_argument("--atmosphere")
    search.add_argument("--tag", action="append", help="Require a tag (repeatable).")
    search.add_argument("--material", help="Original ingredient name.")
    search.add_argument("--stull", help="Dry-base Stull region.")
    search.add_argument("--min-coe", type=float, help="Minimum COE (10^-7/C).")
    search.add_argument("--max-coe", type=float, help="Maximum COE (10^-7/C).")
    search.add_argument("--min-ratio", type=float, help="Minimum molar SiO2:Al2O3 ratio.")
    search.add_argument("--max-ratio", type=float, help="Maximum molar SiO2:Al2O3 ratio.")
    search.set_defaults(func=_library_search)

    remove = actions.add_parser("remove", help="Remove a saved recipe.")
    remove.add_argument("name")
    remove.set_defaults(func=_library_remove)


def _target(studio: Studio, args: argparse.Namespace) -> None:
    if not args.from_recipe and not args.oxide:
        raise ValidationError("Specify --from RECIPE or at least one --oxide OXIDE=MOLES.")
    for flag, value in (("--sio2", args.sio2), ("--al2o3", args.al2o3)):
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValidationError(f"{flag} must be finite and non-negative.")
    ratio = args.sio2_al2o3
    if ratio is not None:
        if not math.isfinite(ratio) or ratio <= 0:
            raise ValidationError("--sio2-al2o3 must be finite and positive.")
        if args.sio2 is not None and args.al2o3 is not None:
            raise ValidationError("Cannot combine --sio2-al2o3 with both --sio2 and --al2o3.")

    overrides = {}
    for raw in args.oxide:
        oxide, separator, amount = raw.partition("=")
        try:
            value = float(amount)
        except ValueError as exc:
            raise ValidationError(f"Invalid oxide target '{raw}'. Use --oxide OXIDE=MOLES.") from exc
        if not separator or not oxide.strip():
            raise ValidationError(f"Invalid oxide target '{raw}'. Use --oxide OXIDE=MOLES.")
        if not math.isfinite(value) or value < 0:
            raise ValidationError(f"Target {oxide.strip()} must be finite and non-negative.")
        overrides[oxide.strip().casefold()] = value

    recipe, baseline = None, None
    target = {}
    if args.from_recipe:
        recipe = Recipe.load(args.from_recipe)
        baseline = studio._source_umf_materials(recipe)
        source_moles = studio.db.oxide_moles_from_recipe(baseline)
        source_umf, _ = studio.db.umf_from_moles(source_moles, FLUXES_DEFAULT)
        target = {oxide.casefold(): value for oxide, value in source_umf.items()}
    target.update(overrides)
    if args.sio2 is not None:
        target["sio2"] = args.sio2
    if args.al2o3 is not None:
        target["al2o3"] = args.al2o3
    if ratio is not None:
        if args.sio2 is not None:
            target["al2o3"] = args.sio2 / ratio
        elif (al2o3 := target.get("al2o3", 0.0)) > 0:
            target["sio2"] = ratio * al2o3
        else:
            raise ValidationError("--sio2-al2o3 requires positive Al2O3 unless --sio2 is supplied.")

    batch = studio.solve_target_umf(
        target, name=recipe.name if recipe else None, source=recipe.source if recipe else "target-umf",
        baseline_materials=baseline, max_materials=args.max_materials, tolerance=args.tolerance,
        weight=args.weight, anchor=args.anchor, weight_mode=args.weight_mode,
        water=args.water, sg=args.sg, powder_density=args.powder_density,
    )
    output = [format_batch(batch, inventory=studio.inventory, show_cost=args.cost)]
    if batch.umf_comparison is not None:
        output.append(format_umf_comparison(batch.umf_comparison))
    if args.umf:
        rows, flux_moles = umf_table_rows(studio.db, batch.materials())
        output.append(format_umf_table("Base UMF (additions excluded):", rows, flux_moles, batch.umf_metrics(studio.db)))
    if args.csv is not None:
        sources = [args.from_recipe] if args.from_recipe else []
        output.append(_write_csv(args.csv, format_batch_csv(batch), sources))
    print("\n\n".join(output))


def _add_batch_options(parser: argparse.ArgumentParser, source_label: str) -> None:
    scaling = parser.add_mutually_exclusive_group()
    scaling.add_argument("--weight", metavar="QUANTITY")
    scaling.add_argument("--anchor", metavar="NAME=QUANTITY")
    parser.add_argument(
        "--weight-mode", choices=WEIGHT_MODES, default="base",
        help="What --weight measures: the dry base, with additions extra, or all dry ingredients (default: %(default)s).",
    )
    liquid = parser.add_mutually_exclusive_group()
    liquid.add_argument("--water", metavar="PERCENT", help="Water as a percentage of dry weight, e.g. 70 or 70%%.")
    liquid.add_argument("--sg", type=float, help="Target slurry specific gravity, e.g. 1.48.")
    parser.add_argument(
        "--powder-density", type=float, default=DEFAULT_POWDER_DENSITY,
        help="Dry powder density in g/cm³ for specific gravity and volume (default: %(default)s).",
    )
    parser.add_argument("--max-materials", type=int, default=6)
    parser.add_argument(
        "--tolerance", type=float, default=DEFAULT_SOLVE_TOLERANCE,
        help=f"Solve error limit per oxide or R2O: this value times max(1, {source_label} UMF) (default: %(default)s).",
    )
    parser.add_argument("--umf", action="store_true")
    parser.add_argument("--csv", type=Path, metavar="PATH", help="Also export the batch weigh sheet as CSV.")
    parser.add_argument("--cost", action="store_true", help="Show batch cost and report any missing prices.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="umf")
    parser.add_argument(
        "--studio", type=Path, metavar="DIR", help="Studio state directory (defaults to UMF_STATE_DIR or .umf_state)."
    )
    commands = parser.add_subparsers(required=True)

    studio = commands.add_parser("studio", help="Manage studio materials, prices, and aliases.")
    actions = studio.add_subparsers(required=True)
    add = actions.add_parser("add")
    add.add_argument("studio_name")
    contributions = add.add_mutually_exclusive_group()
    contributions.add_argument("--material")
    contributions.add_argument("--contains", action="extend", nargs="+", metavar="MATERIAL=FRACTION")
    add.add_argument("--notes", default="")
    add.set_defaults(func=_add)

    remove = actions.add_parser("remove")
    remove.add_argument("studio_name")
    remove.set_defaults(func=_remove)

    price = actions.add_parser("price", help="Set the unit price of a stocked material.")
    price.add_argument("studio_name", metavar="MATERIAL")
    price.add_argument("price", metavar="AMOUNT/UNIT", help="Price per unit of weight, e.g. 4.50/kg or 2.00/lb.")
    price.set_defaults(func=_price)

    alias = actions.add_parser("alias")
    alias.add_argument("source_term", nargs="?")
    alias.add_argument("material", nargs="?")
    alias.add_argument("--remove", metavar="SOURCE_TERM")
    alias.set_defaults(func=_alias)

    actions.add_parser("list").set_defaults(func=_list)
    actions.add_parser("check").set_defaults(func=_check)
    _add_material_commands(actions.add_parser("material", help="Manage custom material oxide analyses."))

    _add_library_commands(commands.add_parser("library", help="Manage saved studio recipes."))

    inspect = commands.add_parser("inspect", help="Import and inspect a source recipe.")
    inspect.add_argument("source")
    inspect.add_argument("--umf", action="store_true")
    inspect.add_argument("--analysis", action="store_true", help="Show dry-base UMF, Mole %, and Weight %.")
    inspect.add_argument("--save", type=Path, metavar="PATH")
    inspect.set_defaults(func=_inspect)

    compare = commands.add_parser("compare", help="Compare source recipes side-by-side.")
    compare.add_argument("recipe_a")
    compare.add_argument("recipe_b")
    compare.add_argument("more_recipes", nargs="*", metavar="recipe")
    compare.add_argument("--analysis", action="store_true", help="Also show Mole %, Weight %, and formula weight.")
    compare.set_defaults(func=_compare)

    batch = commands.add_parser("batch", help="Prepare a weighable batch from a source recipe.")
    batch.add_argument("source")
    batch.add_argument("--strict", action="store_true", help="Use 1:1 stock matching rather than rebalancing UMF.")
    batch.add_argument("--swap", action="append", metavar="FROM=TO")
    _add_batch_options(batch, "source")
    batch.set_defaults(func=_batch)

    target = commands.add_parser("target", help="Synthesize a studio batch from target oxide moles.")
    target.add_argument("--oxide", action="append", default=[], metavar="OXIDE=MOLES", help="Set a target oxide amount.")
    target.add_argument("--from", dest="from_recipe", metavar="RECIPE", help="Start from an existing recipe's base UMF.")
    target.add_argument("--sio2", type=float, help="Override target silica.")
    target.add_argument("--al2o3", type=float, help="Override target alumina.")
    target.add_argument("--sio2-al2o3", type=float, help="Set the target molar silica-to-alumina ratio.")
    _add_batch_options(target, "target")
    target.set_defaults(func=_target)

    blend = commands.add_parser("blend", help="Blend source recipes by dry base weight.")
    blend_types = blend.add_subparsers(dest="blend_type", required=True)
    line = blend_types.add_parser("line", help="Blend between two recipes.")
    triaxial = blend_types.add_parser("triaxial", help="Blend between three corner recipes.")
    triaxial.add_argument("recipe_a")
    triaxial.add_argument("recipe_b")
    triaxial.add_argument("recipe_c")
    line.add_argument("recipe_a")
    line.add_argument("recipe_b")
    for subcommand in (line, triaxial):
        subcommand.add_argument("--steps", type=int, default=5, help="Points or triangular rows (default: %(default)s).")
    biaxial = blend_types.add_parser("biaxial", help="Blend a grid between four corner recipes.")
    biaxial.add_argument("recipe_a", help="Top-left corner.")
    biaxial.add_argument("recipe_b", help="Top-right corner.")
    biaxial.add_argument("recipe_c", help="Bottom-left corner.")
    biaxial.add_argument("recipe_d", help="Bottom-right corner.")
    biaxial.add_argument("--rows", type=int, default=5, help="Grid rows (default: %(default)s).")
    biaxial.add_argument("--cols", type=int, default=5, help="Grid columns (default: %(default)s).")
    for subcommand in (line, triaxial, biaxial):
        subcommand.add_argument("--umf", action="store_true", help="Show dry-base UMF and glaze metrics.")
        subcommand.add_argument("--csv", type=Path, metavar="PATH", help="Also export the test tile sheet as CSV.")
        subcommand.set_defaults(func=_blend)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(Studio.load(args.studio), args)
    except UmfError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0
