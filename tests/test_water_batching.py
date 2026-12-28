import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from formatting import format_batch
from ontology import StudioRecipeLine
from umf import Batch, Recipe, Studio, ValidationError, main, water_percent_for_sg


def batch(*lines, **options) -> Batch:
    return Batch(
        name=None,
        source="test",
        provider="generic",
        mode="strict",
        lines=[StudioRecipeLine(name, contributions, amount, role, "test") for name, contributions, amount, role in lines],
        **options,
    )


BASE = ("Custer", {"Custer": 1.0}, 100.0, "base")
ADDITION = ("RIO", {"Iron Oxide, Red": 1.0}, 10.0, "addition")
SOLUTION = ("Soda Solution", {"Soda Ash": 0.2}, 50.0, "base")  # 10 dry, 40 liquid


class BrongniartTests(unittest.TestCase):
    def test_known_value(self) -> None:
        self.assertAlmostEqual(water_percent_for_sg(1.48), 100 * 1.12 / (2.6 * 0.48))

    def test_satisfies_brongniart_dry_weight_formula(self) -> None:
        for sg, density in ((1.2, 2.6), (1.48, 2.6), (1.8, 2.5)):
            with self.subTest(sg=sg, density=density):
                water = water_percent_for_sg(sg, density) / 100
                volume = 1 / density + water
                self.assertAlmostEqual((1 + water) / volume, sg)
                self.assertAlmostEqual((sg - 1) * density / (density - 1) * volume, 1)

    def test_rejects_out_of_range_values(self) -> None:
        nan, inf = float("nan"), float("inf")
        for sg, density in ((1.0, 2.6), (0.9, 2.6), (2.6, 2.6), (3.0, 2.6), (nan, 2.6), (inf, 2.6),
                            (1.48, 1.0), (1.48, nan), (1.48, inf)):
            with self.subTest(sg=sg, density=density), self.assertRaises(ValidationError):
                water_percent_for_sg(sg, density)


class BatchWaterTests(unittest.TestCase):
    def test_weight_modes(self) -> None:
        for mode, expected, dry in (("base", [1000, 100], 1100), ("total", [1000 * 100 / 110, 1000 * 10 / 110], 1000)):
            with self.subTest(mode=mode):
                result = batch(BASE, ADDITION, weight_amount=1000, weight_unit="g", weight_mode=mode)
                for (_line, amount), value in zip(result.scaled_lines(), expected):
                    self.assertAlmostEqual(amount, value)
                self.assertAlmostEqual(result.dry_weight(), dry)

    def test_base_mode_needs_a_base(self) -> None:
        with self.assertRaises(ValidationError):
            batch(ADDITION, weight_amount=100, weight_unit="g").scaled_lines()

    def test_water_percent(self) -> None:
        slurry = batch(BASE, ADDITION, weight_amount=1000, weight_unit="g", water_percent=70).slurry()
        self.assertAlmostEqual(slurry.water_weight, 770)
        self.assertAlmostEqual(slurry.milliliters(slurry.water_weight), 770)
        self.assertAlmostEqual(slurry.total_weight, 1870)
        self.assertAlmostEqual(slurry.volume_ml, 1100 / 2.6 + 770)
        self.assertAlmostEqual(slurry.sg, 1870 / (1100 / 2.6 + 770))

    def test_target_sg_round_trips_and_converts_units(self) -> None:
        slurry = batch(BASE, weight_amount=2, weight_unit="lb", sg=1.48).slurry()
        self.assertAlmostEqual(slurry.sg, 1.48)
        self.assertAlmostEqual(slurry.milliliters(slurry.water_weight), slurry.water_weight * 453.59237)
        self.assertAlmostEqual(slurry.volume_ml, slurry.total_weight * 453.59237 / 1.48)

    def test_stock_solution_liquid_counts_as_water(self) -> None:
        result = batch(BASE, SOLUTION, weight_amount=1100, weight_unit="g", water_percent=70)
        slurry = result.slurry()
        self.assertAlmostEqual(slurry.dry_weight, 1100)
        self.assertAlmostEqual(slurry.stock_liquid_weight, 400)
        self.assertAlmostEqual(slurry.water_to_add, 370)
        self.assertIn("to add: 370.00 g (370.0 mL)", format_batch(result))
        with self.assertRaises(ValidationError):
            batch(BASE, SOLUTION, water_percent=30).slurry()

    def test_parts_have_no_milliliters(self) -> None:
        output = format_batch(batch(BASE, water_percent=70))
        self.assertIn("Dry total: 100.00 parts", output)
        self.assertIn("Water: 70.00 parts\n", output)
        self.assertNotIn("mL", output)

    def test_anchor_unit_is_used(self) -> None:
        result = batch(BASE, anchor_name="Custer", anchor_amount=1, anchor_unit="kg", water_percent=50)
        self.assertIn("Water: 0.50 kg (500.0 mL)", format_batch(result))


class MakeBatchAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.studio = Studio.load(directory.name)
        self.studio.add_material("Custer")
        self.recipe = Path(directory.name) / "recipe.txt"
        self.recipe.write_text("Custer 100\n", encoding="utf-8")

    def test_make_batch_rejects_invalid_water_options(self) -> None:
        recipe = Recipe.load(self.recipe)
        for options in (
            {"water": "abc"}, {"water": "0"}, {"water": "-5%"}, {"water": "nan"}, {"water": "70", "sg": 1.4},
            {"sg": 1.0}, {"sg": 2.6}, {"powder_density": 1.0}, {"weight_mode": "wet"},
        ):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                self.studio.make_batch(recipe, strict=True, **options)

    def run_cli(self, *options: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(["--studio", str(self.studio.state_dir), "batch", str(self.recipe), "--strict", *options])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_cli(self) -> None:
        for water in ("70", "70%"):
            code, out, _ = self.run_cli("--weight", "1000g", "--weight-mode", "total", "--water", water)
            self.assertEqual(code, 0)
            for text in ("Batch: 1000 g dry total", "Water: 700.00 g (700.0 mL)", "Wet slurry total: 1700.00 g",
                         "Estimated slurry volume: 1084.6 mL", "Effective water: 70.00%", "Effective SG: 1.567"):
                self.assertIn(text, out)
        code, out, _ = self.run_cli("--weight", "1000g", "--sg", "1.48", "--powder-density", "2.5")
        self.assertEqual(code, 0)
        self.assertIn("Effective SG: 1.480 (powder density 2.5 g/cm³)", out)
        self.assertEqual(self.run_cli("--sg", "1.0")[0], 2)
        self.assertEqual(self.run_cli("--sg", "1.4", "--water", "70")[0], 2)


if __name__ == "__main__":
    unittest.main()
