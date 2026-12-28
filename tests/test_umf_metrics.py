import math
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from batch import classify_stull
from umf import DatabaseError, Recipe, Studio, UMFMetrics, calculate_umf_metrics, main


class TestUMFMetrics(unittest.TestCase):
    glaze = "40 Custer\n30 Flint\n20 Whiting\n10 EPK\n"
    base = {"Custer": 40, "Flint": 30, "Whiting": 20, "EPK": 10}

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.studio = Studio.load(directory.name)
        self.source = Path(directory.name) / "glaze.txt"
        self.source.write_text(self.glaze + "+5 Rutile\n", encoding="utf-8")

    def test_calculates_leach_4321_with_bundled_materials(self) -> None:
        metrics = calculate_umf_metrics(self.studio.db, self.base)
        self.assertIsInstance(metrics, UMFMetrics)
        # Fired weights from the CSV: SiO2 61.546, Al2O3 10.552, Na2O 1.8, K2O 4.04,
        # MgO 0.019, CaO 11.334, Fe2O3 0.109, TiO2 0.100. Total: 89.5 from 100 dry parts.
        self.assertAlmostEqual(metrics.sio2_al2o3, 9.896751663)
        self.assertAlmostEqual(metrics.r2o_ro, 0.355073074)
        self.assertAlmostEqual(metrics.loi, 10.5)
        self.assertAlmostEqual(metrics.coe, 51.956324022)
        self.assertEqual(metrics.coe_model, "English & Turner (supplemented)")
        self.assertEqual(metrics.coe_units, "x 10^-7/C")
        self.assertEqual((metrics.stull_region, metrics.stull_notes), ("glossy", ""))
        scaled = calculate_umf_metrics(self.studio.db, {mat: amount * 10 for mat, amount in self.base.items()})
        self.assertEqual((scaled.stull_region, scaled.stull_notes), (metrics.stull_region, metrics.stull_notes))

    def test_loi_uses_oxide_sums_instead_of_total(self) -> None:
        db = self.studio.db
        self.assertAlmostEqual(db.material_loi("Rutile"), 3.6)
        self.assertAlmostEqual(db.material_loi("Yellow Banks 101"), 9.44)
        self.assertEqual(db.material_loi("3124 (Frit)"), 0.0)
        # Boron contributes -6.53 per weight percent to this frit's expansion.
        self.assertAlmostEqual(
            calculate_umf_metrics(db, {"3124 (Frit)": 100}).coe,
            10 * (55.31 * .5 - 13.77 * 6.53 + 9.9 * 1.4 + 6.24 * 41.6 + .68 * 39 + 14.11 * 16.3 + .03 * 10.6) / 100.04,
        )

    def test_handles_undefined_ratios_empty_base_and_unknown_material(self) -> None:
        db = self.studio.db
        soda_ash = calculate_umf_metrics(db, {"Soda Ash": 100})
        self.assertTrue(math.isnan(soda_ash.sio2_al2o3))
        self.assertTrue(math.isnan(soda_ash.r2o_ro))
        self.assertTrue(math.isfinite(soda_ash.coe))
        self.assertEqual(soda_ash.stull_region, "undefined")
        self.assertEqual(calculate_umf_metrics(db, {"Tin Oxide": 100}).stull_region, "undefined")
        for base in ({}, {"Whiting": 0}):
            with self.subTest(base=base):
                metrics = calculate_umf_metrics(db, base)
                for value in (metrics.sio2_al2o3, metrics.r2o_ro, metrics.loi, metrics.coe):
                    self.assertTrue(math.isnan(value))
                self.assertEqual((metrics.stull_region, metrics.stull_notes), ("undefined", ""))
        with self.assertRaisesRegex(DatabaseError, "Canonical material not found"):
            calculate_umf_metrics(db, {"Unknown": 1})

    def test_inspection_and_batch_expose_source_and_result_metrics(self) -> None:
        recipe = Recipe.load(self.source)
        expected = calculate_umf_metrics(self.studio.db, self.base)
        self.assertIsNone(self.studio.inspect(recipe).source_metrics)
        self.assertEqual(self.studio.inspect(recipe, include_umf=True).source_metrics, expected)

        for material in (*self.base, "Rutile", "Dolomite"):
            self.studio.add_material(material, save=False)
        batch = self.studio.make_batch(
            recipe, strict=True, swaps={"Whiting": "Dolomite"}, weight="1kg",
        )
        actual = batch.umf_metrics(self.studio.db)
        self.assertAlmostEqual(actual.sio2_al2o3, expected.sio2_al2o3)
        self.assertAlmostEqual(actual.r2o_ro, 0.327522374)
        self.assertAlmostEqual(actual.loi, 11.256)
        self.assertAlmostEqual(actual.coe, 45.200993870)
        self.assertEqual(batch.umf_comparison.source_metrics, expected)
        self.assertEqual(batch.umf_comparison.result_metrics, actual)

    def test_additions_only_have_no_umf_rows(self) -> None:
        self.source.write_text("+5 Rutile\n", encoding="utf-8")
        self.studio.add_material("Rutile", save=False)
        inspection = self.studio.inspect(self.source, include_umf=True)
        self.assertIsNone(inspection.source_umf_rows)
        self.assertTrue(math.isnan(inspection.source_metrics.loi))
        batch = self.studio.make_batch(self.source, strict=True)
        self.assertEqual(batch.umf_comparison.rows, [])
        self.assertTrue(math.isnan(batch.umf_comparison.source_metrics.coe))
        self.assertTrue(math.isnan(batch.umf_metrics(self.studio.db).coe))

    def test_cli_shows_metrics_in_summary_and_comparison(self) -> None:
        for material in (*self.base, "Rutile", "Dolomite"):
            self.studio.add_material(material, save=False)
        self.studio.save()
        cli = ["--studio", str(self.studio.state_dir)]
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*cli, "inspect", str(self.source), "--umf"]), 0)
        self.assertRegex(output.getvalue(), r"SiO2:Al2O3\s+9\.896752")
        self.assertRegex(output.getvalue(), r"R2O:RO\s+0\.355073")
        self.assertRegex(output.getvalue(), r"LOI \(%\)\s+10\.500000")
        self.assertRegex(output.getvalue(), r"COE \(English & Turner \(supplemented\), x 10\^-7/C\)\s+51\.956324")
        self.assertRegex(output.getvalue(), r"Stull region\s+glossy")

        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([
                *cli, "batch", str(self.source), "--strict", "--swap", "Whiting=Dolomite", "--umf",
            ]), 0)
        comparison, result = output.getvalue().split("Base UMF (additions excluded):")
        self.assertRegex(comparison, r"SiO2:Al2O3\s+9\.896752\s+9\.896752")
        self.assertRegex(comparison, r"R2O:RO\s+0\.355073\s+0\.327522")
        self.assertRegex(comparison, r"LOI \(%\)\s+10\.500000\s+11\.256000")
        self.assertRegex(comparison, r"COE \([^\n]+\)\s+51\.956324\s+45\.200994")
        self.assertRegex(result, r"COE \([^\n]+\)\s+45\.200994")
        self.assertRegex(comparison, r"Stull region\s+glossy\s+glossy")
        self.assertRegex(result, r"Stull region\s+glossy")

    def test_stull_surface_regions_and_crazing_overlap(self) -> None:
        cases = (
            ((3.0, 0.8), ("matte", "")),
            ((3.0, 0.65), ("satin", "")),
            ((3.0, 0.4), ("glossy", "")),
            ((3.0, 0.24), ("glossy", "on the Stull crazing boundary")),
            ((2.7, 0.2), ("glossy", "in the Stull crazing region")),
            ((6.0, 0.6), ("glossy", "")),
        )
        for coordinates, expected in cases:
            with self.subTest(coordinates=coordinates):
                self.assertEqual(classify_stull(*coordinates), expected)
        for coordinates, note in (((2.8, 1.0), "unfused"), ((4.8, 0.365), "under-fired"), ((6.0, 0.3), "under-fired")):
            with self.subTest(coordinates=coordinates):
                region, notes = classify_stull(*coordinates)
                self.assertEqual(region, "unmelted")
                self.assertIn(note, notes)

    def test_stull_undefined_coordinates(self) -> None:
        for coordinates in ((None, 0.3), (3.0, None), (math.nan, 0.3), (3.0, math.inf)):
            with self.subTest(coordinates=coordinates):
                self.assertEqual(classify_stull(*coordinates), ("undefined", ""))
        for coordinates in ((0.1, 0.3), (3.0, 1.2), (8.0, 0.5)):
            with self.subTest(coordinates=coordinates):
                self.assertEqual(classify_stull(*coordinates), ("undefined", "outside the Stull chart"))
