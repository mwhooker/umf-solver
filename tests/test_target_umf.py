import io
import math
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from constants import FLUXES_DEFAULT
from umf import Recipe, SolverError, Studio, ValidationError, main, normalize_target_umf


TARGET = {"SiO2": 3.5, "Al2O3": 0.4, "CaO": 0.7, "K2O": 0.3}
OXIDES = tuple(arg for oxide, amount in TARGET.items() for arg in ("--oxide", f"{oxide}={amount}"))


class TargetUmfTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.studio = Studio.load(directory.name)
        for name in ("Custer", "Whiting", "Flint", "Alumina Hydrate"):
            self.studio.add_material(name)
        self.recipe = Path(directory.name) / "source.txt"
        self.recipe.write_text("Custer 50\nWhiting 20\nFlint 20\nAlumina Hydrate 10\n", encoding="utf-8")

    def run_cli(self, *options: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(["--studio", str(self.studio.state_dir), "target", *options])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_direct_synthesis(self) -> None:
        self.studio.add_material("Potassium/Kalium Feldspar")
        batch = self.studio.solve_target_umf(TARGET, max_materials=4, tolerance=0.1)
        self.assertEqual(batch.mode, "target")
        self.assertAlmostEqual(sum(batch.materials().values()), 100)
        self.assertEqual(batch.materials("addition"), {})
        self.assertLessEqual(len(batch.lines), 4)
        self.assertEqual({line.derivation_reason for line in batch.lines}, {"target_umf_synthesis"})
        comparison = batch.umf_comparison
        self.assertEqual(comparison.source_label, "target")
        self.assertEqual(comparison.outside_tolerance, [])
        rows = {row.oxide: row for row in comparison.rows}
        for oxide, value in TARGET.items():
            self.assertEqual(rows[oxide].source_umf, value)
            self.assertLessEqual(abs(rows[oxide].result_umf - value), 0.1)
        self.assertAlmostEqual(comparison.source_metrics.sio2_al2o3, 8.75)
        self.assertAlmostEqual(comparison.source_metrics.r2o_ro, 0.3 / 0.7)
        self.assertTrue(math.isnan(comparison.source_metrics.loi))
        self.assertTrue(math.isfinite(comparison.source_metrics.coe))
        self.assertNotEqual(comparison.source_metrics.stull_region, "undefined")

    def test_flux_normalization(self) -> None:
        moles = {oxide.lower(): value * 5 for oxide, value in TARGET.items()}
        self.assertEqual(normalize_target_umf(self.studio.db, moles), TARGET)
        batch = self.studio.solve_target_umf(moles)
        self.assertEqual({row.oxide: row.source_umf for row in batch.umf_comparison.rows}["SiO2"], 3.5)
        for target in ({}, {"SiO2": 3.5}, {"CaO": 0.0}, {"CaO": 1.0, "R2O": 0.2},
                       {"CaO": 1.0, "SiO2": -1.0}, {"CaO": 1.0, "SiO2": math.nan}):
            with self.subTest(target=target), self.assertRaises(ValidationError):
                self.studio.solve_target_umf(target)

    def test_exact_target_with_stock_solution(self) -> None:
        for material in ("Custer", "Whiting", "Flint", "Alumina Hydrate"):
            self.studio.remove_material(material)
        self.studio.add_material("Custer slurry", contains=["Custer=0.8"])
        moles = self.studio.db.oxide_moles_from_recipe({"Custer": 100})
        batch = self.studio.solve_target_umf(moles, tolerance=0, max_materials=1, anchor="Custer slurry=100g", water=50)
        self.assertEqual(batch.lines[0].name, "Custer slurry")
        self.assertAlmostEqual(batch.materials()["Custer"], 100)
        self.assertAlmostEqual(batch.dry_weight(), 80)
        self.assertAlmostEqual(batch.slurry().water_to_add, 20)

    def test_api_rejects_invalid_batch_options(self) -> None:
        for options in ({"weight": "10g", "anchor": "Custer=5g"}, {"weight_mode": "wet"}, {"tolerance": -1},
                        {"max_materials": 0}, {"water": 0}, {"water": 70, "sg": 1.48}, {"sg": 1.0},
                        {"powder_density": 1.0}):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                self.studio.solve_target_umf(TARGET, **options)

    def test_no_stock_or_flux_stock(self) -> None:
        for material in ("Custer", "Whiting", "Flint", "Alumina Hydrate"):
            self.studio.remove_material(material)
        with self.assertRaisesRegex(SolverError, "No available studio materials"):
            self.studio.solve_target_umf(TARGET)
        self.studio.add_material("Alumina Hydrate")
        with self.assertRaisesRegex(SolverError, "supply enough flux"):
            self.studio.solve_target_umf(TARGET)

    def test_refuses_out_of_tolerance(self) -> None:
        with self.assertRaises(SolverError) as error:
            self.studio.solve_target_umf(TARGET, max_materials=1, tolerance=0.02)
        self.assertTrue(error.exception.outside_tolerance)
        self.assertIn("target UMF", error.exception.comparison)
        code, out, err = self.run_cli(*OXIDES, "--max-materials", "1", "--tolerance", "0.02")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("out of tolerance", err)
        self.assertIn("result UMF", err)

    def test_refuses_unrequested_oxide_outside_tolerance(self) -> None:
        for material in ("Whiting", "Flint", "Alumina Hydrate"):
            self.studio.remove_material(material)
        moles = self.studio.db.oxide_moles_from_recipe({"Custer": 100})
        del moles["SiO2"]
        with self.assertRaises(SolverError) as error:
            self.studio.solve_target_umf(moles, tolerance=0.01)
        self.assertEqual(error.exception.outside_tolerance, ["SiO2"])

    def test_cli_direct_with_scaling_and_water(self) -> None:
        code, out, err = self.run_cli(*OXIDES, "--weight", "500g", "--weight-mode", "total", "--water", "70%", "--umf")
        self.assertEqual(code, 0, err)
        for label in ("Studio recipe:", "target UMF", "result UMF", "Glaze metrics:", "Batch: 500 g dry total",
                      "Water: 350.00 g", "Base UMF (additions excluded):"):
            self.assertIn(label, out)
        code, out, err = self.run_cli(*OXIDES, "--anchor", "Custer=100g", "--sg", "1.48", "--powder-density", "2.5")
        self.assertEqual(code, 0, err)
        self.assertIn("Scaled on: Custer=100 g", out)
        self.assertIn("Effective SG: 1.480 (powder density 2.5 g/cm³)", out)

    def test_cli_from_adjusts_source_chemistry(self) -> None:
        baseline = self.studio._source_umf_materials(Recipe.load(self.recipe))
        moles = self.studio.db.oxide_moles_from_recipe(baseline)
        source, _ = self.studio.db.umf_from_moles(moles, FLUXES_DEFAULT)
        cases = (
            ((), source["SiO2"], source["Al2O3"]),
            (("--oxide", "sIo2=3.5"), 3.5, source["Al2O3"]),
            (("--sio2", "3.5", "--al2o3", "0.5"), 3.5, 0.5),
            (("--al2o3", "0.5", "--sio2-al2o3", "7"), 3.5, 0.5),
            (("--sio2", "3.5", "--sio2-al2o3", "7"), 3.5, 0.5),
            (("--sio2-al2o3", "7"), 7 * source["Al2O3"], source["Al2O3"]),
        )
        for options, silica, alumina in cases:
            with self.subTest(options=options):
                code, out, err = self.run_cli("--from", str(self.recipe), *options)
                self.assertEqual(code, 0, err)
                for oxide, value in (("SiO2", silica), ("Al2O3", alumina), ("CaO", source["CaO"])):
                    self.assertRegex(out, rf"(?m)^\s*{oxide}\s+{value:.6f}\s")

    def test_cli_validates_oxide_and_ratio_options(self) -> None:
        cases = (
            ((), "Specify --from"),
            (("--sio2", "3.5"), "Specify --from"),
            (("--oxide", "CaO"), "Use --oxide OXIDE=MOLES"),
            (("--oxide", "=1"), "Use --oxide OXIDE=MOLES"),
            (("--oxide", "CaO=x"), "Use --oxide OXIDE=MOLES"),
            (("--oxide", "BadOxide=1"), "Unknown target oxide"),
            (("--oxide", "CaO=-1"), "finite and non-negative"),
            (("--oxide", "CaO=inf"), "finite and non-negative"),
            (("--oxide", "SiO2=3.5"), "positive flux sum"),
            ((*OXIDES, "--sio2", "-1"), "--sio2 must be finite and non-negative"),
            ((*OXIDES, "--al2o3", "nan"), "--al2o3 must be finite and non-negative"),
            ((*OXIDES, "--sio2-al2o3", "0"), "--sio2-al2o3 must be finite and positive"),
            ((*OXIDES, "--sio2", "3", "--al2o3", "0.5", "--sio2-al2o3", "6"), "Cannot combine"),
            (("--oxide", "CaO=1", "--sio2-al2o3", "6"), "requires positive Al2O3"),
        )
        for options, message in cases:
            with self.subTest(options=options):
                code, out, err = self.run_cli(*options)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn(message, err)


if __name__ == "__main__":
    unittest.main()
