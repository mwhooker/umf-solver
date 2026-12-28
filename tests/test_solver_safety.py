import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from constants import DEFAULT_TARGETS, FLUXES_DEFAULT
from db import OxideDB
from ontology import OntologyCatalog
from recipe import SourceRecipeLine
from solver import solve_base_reformulation
from state import MaterialMappings, StudioInventory
from umf import Recipe, ResolutionError, SolverError, Studio, ValidationError


ROOT = Path(__file__).resolve().parents[1]


class SolverSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = OxideDB.load(ROOT / "umf_data" / "data.csv")
        cls.catalog = OntologyCatalog.load(ROOT / "umf_data" / "ontology_catalog.json")

    @staticmethod
    def source_recipe(*lines) -> Recipe:
        return Recipe(
            name="Solver safety test",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine(material, amount, role, "generic", idx)
                for idx, (material, amount, role) in enumerate(lines)
            ],
        )

    def run_solve(self, recipe: Recipe, inventory: StudioInventory, *options):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            recipe_path = state_dir / "source.json"
            recipe.save(recipe_path)
            inventory.save(state_dir / "studio_inventory.json")
            return subprocess.run(
                [sys.executable, str(ROOT / "umf.py"), "--studio", tmpdir,
                 "batch", str(recipe_path), *options],
                capture_output=True, text=True, check=False,
            )

    def test_cli_refuses_out_of_tolerance_match(self) -> None:
        recipe = self.source_recipe(("Custer", 100, "base"))
        inventory = StudioInventory()
        inventory.add("Whiting", "Whiting")

        refused = self.run_solve(recipe, inventory)
        self.assertEqual(refused.returncode, 2)
        self.assertNotIn("Solved studio recipe", refused.stdout)
        self.assertIn("out of tolerance", refused.stderr)
        self.assertRegex(refused.stderr, r"SiO2\s+6\.\d+\s+0\.000000\s+6\.\d+")
        self.assertIn("source UMF", refused.stderr)
        self.assertIn("result UMF", refused.stderr)

        accepted = self.run_solve(recipe, inventory, "--tolerance", "1")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("Solved studio recipe", accepted.stdout)
        self.assertRegex(accepted.stdout, r"SiO2\s+6\.\d+\s+0\.000000\s+6\.\d+")

    def test_batch_reports_tolerance_errors_as_data(self) -> None:
        studio = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())
        studio.add_material("Whiting", save=False)
        recipe = self.source_recipe(("Custer", 100, "base"))
        with self.assertRaises(SolverError) as error:
            studio.make_batch(recipe)
        self.assertIn("SiO2", error.exception.outside_tolerance)
        self.assertIn("result UMF", error.exception.comparison)
        comparison = studio.make_batch(recipe, tolerance=1).umf_comparison
        self.assertEqual(comparison.outside_tolerance, [])
        self.assertGreater(next(row.source_umf for row in comparison.rows if row.oxide == "SiO2"), 6)

    def test_batch_rejects_invalid_scale_or_swap(self) -> None:
        studio = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())
        studio.add_material("Custer", save=False)
        recipe = self.source_recipe(("Custer", 100, "base"))
        for options in ({"weight": "10mg"}, {"weight": "10g", "anchor": "Custer=1g"}, {"anchor": "Missing=1g"}):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                studio.make_batch(recipe, strict=True, **options)
        for swaps in (["Custer"], ["Custer=Unlisted"], {"Custer": "Whiting"}):
            with self.subTest(swaps=swaps), self.assertRaises(ResolutionError):
                studio.make_batch(recipe, swaps=swaps)

    def test_auto_substitution_does_not_require_stock_banned_by_explicit_swap(self) -> None:
        studio = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())
        studio.add_material("Mahavir", save=False)
        studio.add_material("Whiting", save=False)
        recipe = self.source_recipe(("Custer", 50, "base"), ("Mahavir", 50, "base"))

        batch = studio.make_batch(recipe, swaps={"Mahavir": "Whiting"}, tolerance=1)

        self.assertEqual(set(batch.materials()), {"Whiting"})
        self.assertAlmostEqual(batch.materials()["Whiting"], 100)

    def test_cli_compares_base_only_by_default(self) -> None:
        recipe = self.source_recipe(("Whiting", 100, "base"), ("Custer", 10, "addition"))
        inventory = StudioInventory()
        inventory.add("Whiting", "Whiting")
        inventory.add("Custer", "Custer")

        result = self.run_solve(recipe, inventory, "--tolerance", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Base UMF comparison (additions excluded)", result.stdout)
        self.assertIn("source UMF", result.stdout)
        self.assertIn("result UMF", result.stdout)
        self.assertRegex(result.stdout, r"CaO\s+1\.000000\s+1\.000000\s+0\.000000")
        self.assertNotRegex(result.stdout, r"(?m)^\s*SiO2\s")

    def test_cli_strict_swap_and_anchor_from_canonical_stock(self) -> None:
        recipe = self.source_recipe(("Custer", 100, "base"), ("Whiting", 5, "addition"))
        inventory = StudioInventory()
        for material in ("Custer", "Mahavir", "Whiting"):
            inventory.add(material, material)
        result = self.run_solve(recipe, inventory, "--strict", "--swap", "Custer=Mahavir",
                                "--anchor", "Mahavir=50g", "--umf")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"base\s+Mahavir\s+50\.00\s+g")
        self.assertRegex(result.stdout, r"addition\s+Whiting\s+2\.50\s+g")
        self.assertIn("Base UMF comparison (additions excluded)", result.stdout)
        self.assertIn("Flux ratios:", result.stdout)

    def test_strict_swap_preserves_dry_mass_from_named_solution(self) -> None:
        studio = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())
        studio.add_material("Soda Ash Solution", contains=["Soda Ash=0.2"], save=False)
        studio.add_material("Custer", save=False)
        recipe = self.source_recipe(("Soda Ash Solution", 100, "base"))
        batch = studio.make_batch(recipe, strict=True, swaps={"Soda Ash": "Custer"})
        self.assertEqual(batch.materials(), {"Custer": 20})

    def test_strict_comparison_uses_canonical_source_when_stock_label_shadows_it(self) -> None:
        studio = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())
        studio.add_material("Custer", material="Mahavir", save=False)
        recipe = self.source_recipe(("Custer", 100, "base"))

        batch = studio.make_batch(recipe, strict=True)

        self.assertEqual(batch.materials(), {"Mahavir": 100})
        inspection = studio.inspect(recipe, include_umf=True)
        source_silica = next(value for oxide, _, value in inspection.source_umf_rows if oxide == "SiO2")
        silica = next(row for row in batch.umf_comparison.rows if row.oxide == "SiO2")
        self.assertAlmostEqual(silica.source_umf, source_silica)
        self.assertNotAlmostEqual(silica.source_umf, silica.result_umf)

    def test_cli_handles_additions_only_and_rejects_invalid_tolerance(self) -> None:
        recipe = self.source_recipe(("Whiting", 5, "addition"))
        inventory = StudioInventory()
        inventory.add("Whiting", "Whiting")

        result = self.run_solve(recipe, inventory)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No base ingredients to compare.", result.stdout)
        for limit in ("nan", "inf", "-0.1"):
            with self.subTest(limit=limit):
                result = self.run_solve(recipe, inventory, "--tolerance", limit)
                self.assertEqual(result.returncode, 2)
                self.assertIn("finite, non-negative", result.stderr)

    def test_solver_minimizes_umf_error_not_flux_scaled_error(self) -> None:
        solved = solve_base_reformulation(
            db=self.db,
            target_base_materials={"Gerstley Borate": 100},
            fixed_base_materials={},
            available_materials=["Dolomite", "Wollastonite"],
            max_materials=1,
            targets=DEFAULT_TARGETS,
            fluxes=FLUXES_DEFAULT,
        )
        self.assertEqual(set(solved), {"Dolomite"})
        self.assertAlmostEqual(solved["Dolomite"], 100)

    def test_solver_includes_lithium_in_source_and_candidate_r2o(self) -> None:
        for source, candidate in (("Lithium Carb", "Soda Ash"), ("Soda Ash", "Lithium Carb")):
            with self.subTest(source=source):
                solved = solve_base_reformulation(
                    db=self.db,
                    target_base_materials={source: 100},
                    fixed_base_materials={},
                    available_materials=["Whiting", candidate],
                    max_materials=1,
                    targets=["R2O"],
                    fluxes=FLUXES_DEFAULT,
                    baseline_base_materials={"Whiting": 100},
                )
                self.assertEqual(set(solved), {candidate})
                self.assertAlmostEqual(solved[candidate], 100)

    def test_material_can_supply_both_base_and_additions(self) -> None:
        recipe = self.source_recipe(("Whiting", 100, "base"), ("Whiting", 5, "addition"))
        inventory = StudioInventory()
        inventory.add("Whiting", "Whiting")

        result = Studio(ROOT, self.db, self.catalog, inventory, MaterialMappings()).make_batch(recipe)
        self.assertEqual([(line.role, line.name, line.amount) for line in result.lines],
                         [("base", "Whiting", 100), ("addition", "Whiting", 5)])

    def test_duplicate_stock_prefers_requested_label_then_dry_sorted_stock(self) -> None:
        inventory = StudioInventory()
        inventory.add("Whiting", "Whiting")
        inventory.add("Silica 325M", "Flint")
        inventory.add("Silica 200M", "Flint")
        inventory.add("A Silica Slurry", contributions={"Flint": 0.5})
        for source, expected in (
            ("Flint", "Silica 200M"), ("Silica 325M", "Silica 325M"), ("A Silica Slurry", "A Silica Slurry")
        ):
            with self.subTest(source=source):
                recipe = self.source_recipe((source, 50, "base"), ("Whiting", 50, "base"))
                result = Studio(ROOT, self.db, self.catalog, inventory, MaterialMappings()).make_batch(recipe)
                flint = next(line for line in result.lines if line.material == "Flint")
                self.assertEqual(flint.name, expected)
                self.assertAlmostEqual(flint.amount, 50)
