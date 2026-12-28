import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

import umf
from batch import umf_table_rows
from umf import DatabaseError, OxideAnalysis, Recipe, Studio, calculate_oxide_analysis, main


class TestOxideAnalysis(unittest.TestCase):
    base = {"Custer": 40, "Flint": 30, "Whiting": 20, "EPK": 10}

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = Studio.load(self.directory).db
        self.source = self.write_recipe("a", "40 Custer\n30 Flint\n20 Whiting\n10 EPK\n+5 Rutile\n")

    def write_recipe(self, name: str, text: str) -> Path:
        path = self.directory / f"{name}.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def run_command(self, *args: str) -> tuple[int, str, str]:
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            result = main(["--studio", str(self.directory), *args])
        return result, stdout.getvalue(), stderr.getvalue()

    def test_modeled_fired_oxide_percentages_and_formula_weight(self) -> None:
        analysis = calculate_oxide_analysis(self.db, self.base)
        self.assertIsInstance(analysis, OxideAnalysis)
        for name in ("OxideAnalysis", "calculate_oxide_analysis"):
            self.assertIn(name, umf.__all__)
        self.assertAlmostEqual(sum(analysis.mole_percent.values()), 100)
        self.assertAlmostEqual(sum(analysis.weight_percent.values()), 100)

        fired_weights = {
            "SiO2": 61.546, "Al2O3": 10.552, "Na2O": 1.8, "K2O": 4.04,
            "MgO": 0.019, "CaO": 11.334, "Fe2O3": 0.109, "TiO2": 0.100,
        }
        expected_moles = {oxide: weight / self.db.mw[oxide] for oxide, weight in fired_weights.items()}
        for oxide in fired_weights:
            with self.subTest(oxide=oxide):
                self.assertAlmostEqual(analysis.mole_percent[oxide], 100 * expected_moles[oxide] / sum(expected_moles.values()))
                self.assertAlmostEqual(analysis.weight_percent[oxide], 100 * fired_weights[oxide] / 89.5)
        rows, flux_moles = umf_table_rows(self.db, self.base)
        self.assertEqual(list(analysis.umf.items()), [(oxide, value) for oxide, _, value in rows])
        self.assertEqual(list(analysis.mole_percent), list(analysis.umf))
        self.assertEqual(list(analysis.weight_percent), list(analysis.umf))
        self.assertAlmostEqual(analysis.formula_weight, sum(value * self.db.mw[ox] for ox, value in analysis.umf.items()))
        self.assertAlmostEqual(analysis.formula_weight, 89.5 / flux_moles)

        scaled = calculate_oxide_analysis(self.db, {name: 10 * value for name, value in self.base.items()})
        for field in ("umf", "mole_percent", "weight_percent"):
            for oxide in analysis.umf:
                self.assertAlmostEqual(getattr(analysis, field)[oxide], getattr(scaled, field)[oxide])
        self.assertAlmostEqual(analysis.formula_weight, scaled.formula_weight)

    def test_empty_flux_free_and_unknown_materials(self) -> None:
        for base in ({}, {"Whiting": 0}):
            with self.subTest(base=base):
                self.assertEqual(calculate_oxide_analysis(self.db, base), OxideAnalysis({}, {}, {}, 0.0))
        with self.assertRaisesRegex(DatabaseError, "Flux sum is zero"):
            calculate_oxide_analysis(self.db, {"Tin Oxide": 100})
        with self.assertRaisesRegex(DatabaseError, "Canonical material not found"):
            calculate_oxide_analysis(self.db, {"Unknown": 1})

    def test_inspect_analysis_uses_same_base_as_umf_without_duplicate_output(self) -> None:
        for flags in (("--analysis",), ("--umf", "--analysis")):
            with self.subTest(flags=flags):
                code, output, errors = self.run_command("inspect", str(self.source), *flags)
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("[addition] Rutile: 5", output)
                self.assertRegex(output, r"Oxide\s+UMF\s+Mole %\s+Weight %")
                analysis = calculate_oxide_analysis(self.db, self.base)
                row = next(line for line in output.splitlines() if line.startswith("SiO2") and not line.startswith("SiO2:"))
                self.assertEqual(row.split(), ["SiO2", f"{analysis.umf['SiO2']:.6f}",
                                               f"{analysis.mole_percent['SiO2']:.6f}", f"{analysis.weight_percent['SiO2']:.6f}"])
                self.assertIn(f"Formula Weight: {analysis.formula_weight:.6f} g/mol", output)
                self.assertEqual(output.count("Glaze metrics:"), 1)
                self.assertNotIn("Source UMF (additions excluded):", output)
                self.assertRegex(output, r"LOI \(%\)\s+10\.500000")

    def test_compare_two_recipes_with_ingredient_and_metric_deltas(self) -> None:
        source = self.write_recipe("b", "80 Custer\n30 Flint\n30 flint\n40 Dolomite\n20 EPK\n+6 Rutile\n")
        saved_recipe = self.directory / "b.json"
        recipe = Recipe.load(source)
        recipe.name = "Dolomite glaze"
        recipe.save(saved_recipe)
        code, output, errors = self.run_command("compare", str(self.source), str(saved_recipe))
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("#2: Dolomite glaze", output)
        self.assertIn("Δ #2 vs #1", output)
        self.assertRegex(output, r"base\s+Flint\s+30\.00\s+30\.00\s+\+0\.00")
        self.assertRegex(output, r"base\s+Dolomite\s+0\.00\s+20\.00\s+\+20\.00")
        self.assertRegex(output, r"base\s+Whiting\s+20\.00\s+0\.00\s+-20\.00")
        self.assertRegex(output, r"addition\s+Rutile\s+5\.00\s+3\.00\s+-2\.00")
        self.assertIn("UMF (additions excluded):", output)
        self.assertNotIn("Mole %", output)
        self.assertNotIn("Weight %", output)
        self.assertNotIn("Formula Weight", output)
        self.assertRegex(output, r"SiO2:Al2O3\s+9\.896752\s+9\.896752\s+\+0\.000000")
        self.assertRegex(output, r"R2O:RO\s+0\.355073\s+0\.327522\s+-0\.027551")
        self.assertRegex(output, r"LOI \(%\)\s+10\.500000\s+11\.256000\s+\+0\.756000")
        self.assertRegex(output, r"COE \([^\n]+\)\s+51\.956324\s+45\.200994\s+-6\.755330")
        self.assertRegex(output, r"Stull region\s+glossy\s+glossy\s+same")

    def test_compare_three_recipes_with_analysis_and_deltas_against_first(self) -> None:
        b = self.write_recipe("b", "40 Custer\n30 Flint\n20 Dolomite\n10 EPK\n")
        c = self.write_recipe("c", "25 Custer\n35 Flint\n25 Whiting\n10 EPK\n5 Zircopax\n")
        code, output, errors = self.run_command("compare", str(self.source), str(b), str(c), "--analysis")
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("Δ #3 vs #1", output)
        self.assertRegex(output, r"base\s+Whiting\s+20\.00\s+0\.00\s+-20\.00\s+25\.00\s+\+5\.00")
        a_analysis = calculate_oxide_analysis(self.db, self.base)
        b_analysis = calculate_oxide_analysis(self.db, {"Custer": 40, "Flint": 30, "Dolomite": 20, "EPK": 10})
        c_analysis = calculate_oxide_analysis(self.db, {"Custer": 25, "Flint": 35, "Whiting": 25, "EPK": 10, "Zircopax": 5})
        for heading, attribute in (("UMF", "umf"), ("Mole %", "mole_percent"), ("Weight %", "weight_percent")):
            with self.subTest(heading=heading):
                table = output.split(f"{heading} (additions excluded):\n", 1)[1].split("\n\n", 1)[0]
                self.assertLess(table.index("Na2O"), table.index("SiO2"))
                row = next(line for line in table.splitlines() if line.startswith("SiO2"))
                a, b, c = (getattr(analysis, attribute)["SiO2"] for analysis in (a_analysis, b_analysis, c_analysis))
                self.assertEqual(row.split(), ["SiO2", f"{a:.6f}", f"{b:.6f}", f"{b-a:+.6f}", f"{c:.6f}", f"{c-a:+.6f}"])
                row = next(line for line in table.splitlines() if line.startswith("ZrO2"))
                value = getattr(c_analysis, attribute)["ZrO2"]
                self.assertEqual(row.split(), ["ZrO2", "0.000000", "0.000000", "+0.000000", f"{value:.6f}", f"{value:+.6f}"])
        line = next(line for line in output.splitlines() if line.startswith("Formula Weight"))
        a, b, c = (analysis.formula_weight for analysis in (a_analysis, b_analysis, c_analysis))
        self.assertEqual(line.split()[-5:], [f"{a:.6f}", f"{b:.6f}", f"{b-a:+.6f}", f"{c:.6f}", f"{c-a:+.6f}"])

    def test_empty_base_and_undefined_values_in_cli(self) -> None:
        empty = self.write_recipe("empty-base", "+5 Rutile\n")
        code, output, errors = self.run_command("inspect", str(empty), "--analysis")
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("No base oxides to analyze.", output)
        code, output, errors = self.run_command("compare", str(empty), str(self.source), "--analysis")
        self.assertEqual((code, errors), (0, ""))
        self.assertRegex(output, r"SiO2\s+—\s+\d+\.\d+\s+—")
        self.assertRegex(output, r"LOI \(%\)\s+—\s+10\.500000\s+—")
        self.assertRegex(output, r"Stull region\s+undefined\s+glossy\s+changed")

    def test_compare_ingredient_deltas_only_for_matching_bases(self) -> None:
        unscaled = self.write_recipe("unscaled", "+8 Rutile\n")
        scaled = self.write_recipe("scaled", "100 Custer\n100 Whiting\n+6 Rutile\n")
        for sources, expected in (
            ((scaled, unscaled, self.source), ["3.00", "8.00", "—", "5.00", "+2.00"]),
            ((unscaled, scaled), ["8.00", "3.00", "—"]),
        ):
            with self.subTest(sources=sources):
                code, output, errors = self.run_command("compare", *map(str, sources))
                self.assertEqual((code, errors), (0, ""))
                row = next(line.split() for line in output.splitlines() if line.startswith("addition"))
                self.assertEqual(row, ["addition", "Rutile", *expected])

    def test_compare_requires_two_sources_and_handles_flux_free_or_unresolved_base(self) -> None:
        with redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit) as exit_context:
            main(["compare", str(self.source)])
        self.assertEqual(exit_context.exception.code, 2)
        self.assertIn("recipe_b", errors.getvalue())
        flux_free = self.write_recipe("flux-free", "100 Tin Oxide\n")
        unknown = self.write_recipe("unknown", "100 Unknown\n")
        for args, message in (
            (("inspect", str(flux_free), "--analysis"), "Flux sum is zero"),
            (("compare", str(self.source), str(flux_free)), "Flux sum is zero"),
            (("compare", str(self.source), str(unknown)), "Cannot compute source UMF"),
        ):
            with self.subTest(args=args):
                code, _, errors = self.run_command(*args)
                self.assertEqual(code, 2)
                self.assertIn(message, errors)
