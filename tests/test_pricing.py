import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from batch import parse_unit_price
from ontology import StudioRecipeLine
from state import StudioInventory
from umf import Batch, BatchCost, Studio, ValidationError, main


class StudioPricingTests(unittest.TestCase):
    def test_price_conversion(self) -> None:
        for raw, expected in (
            ("4.50/kg", 4.50),
            ("0.01/g", 10.0),
            ("2.00/lb", 2000 / 453.59237),
            ("0.25/oz", 250 / 28.349523125),
            (" $2.00 / POUNDS ", 2000 / 453.59237),
            ("1.50/kilogram", 1.50),
            ("0/grams", 0.0),
        ):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(parse_unit_price(raw), expected)

    def test_invalid_price(self) -> None:
        for raw in ("", "4.50", "4.50/", "4.50/liter", "1/kg/lb", "/kg", "abc/kg",
                    "-1/kg", "nan/kg", "inf/kg", "1e308/g"):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                parse_unit_price(raw)

    def test_legacy_inventory_loads_and_saves_optional_price(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "studio_inventory.json"
            data = {"items": [
                {"name": "Custer", "contributions": {"Custer": 1.0}, "notes": "feldspar"},
                {"name": "Whiting", "contributions": {"Whiting": 1.0}, "notes": ""},
            ]}
            path.write_text(json.dumps(data), encoding="utf-8")
            studio = Studio.load(directory)
            self.assertIsNone(studio.inventory.items[0].price_per_kg)
            self.assertEqual(studio.set_price(" custer ", "2.00/lb").notes, "feldspar")
            data["items"][0]["price_per_kg"] = 2000 / 453.59237
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["items"][1], data["items"][1])
            self.assertAlmostEqual(saved["items"][0]["price_per_kg"], data["items"][0]["price_per_kg"])
            self.assertEqual(StudioInventory.load(path), studio.inventory)


class BatchCostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inventory = StudioInventory()
        self.inventory.add("Dry feldspar", material="Custer").price_per_kg = 5.0
        self.inventory.add("Soda stock", contributions={"Soda Ash": 0.2}).price_per_kg = 1.0
        self.lines = [
            StudioRecipeLine("Dry feldspar", {"Custer": 1.0}, 100, "base", "test"),
            StudioRecipeLine("Soda stock", {"Soda Ash": 0.2}, 50, "base", "test"),
            StudioRecipeLine("Dry feldspar", {"Custer": 1.0}, 10, "addition", "test"),
        ]

    def batch(self, **options) -> Batch:
        return Batch(None, "test", "generic", self.lines, "strict", **options)

    def test_scaled_stock_solution_and_additions(self) -> None:
        batch = self.batch(weight_amount=1100, weight_unit="g", water_percent=70)
        cost = batch.cost(self.inventory)
        self.assertIsInstance(cost, BatchCost)
        self.assertEqual(cost.ingredient_costs, {"Dry feldspar": 5.5, "Soda stock": 0.5})
        self.assertEqual(cost.total_cost, 6)
        self.assertAlmostEqual(cost.cost_per_kg_dry, 5)
        self.assertEqual(cost.unpriced_materials, [])

    def test_anchor_and_parts(self) -> None:
        unscaled = self.batch().cost(self.inventory)
        self.assertEqual(unscaled.ingredient_costs, {})
        self.assertIsNone(unscaled.total_cost)
        self.assertAlmostEqual(unscaled.cost_per_kg_dry, 5)
        anchored = self.batch(anchor_name="Soda stock", anchor_amount=1, anchor_unit="lb").cost(self.inventory)
        self.assertAlmostEqual(anchored.ingredient_costs["Soda stock"], 0.45359237)
        self.assertAlmostEqual(anchored.total_cost, 12 * 0.45359237)
        self.assertAlmostEqual(anchored.cost_per_kg_dry, unscaled.cost_per_kg_dry)

    def test_missing_prices_and_free_material(self) -> None:
        batch = self.batch(weight_amount=1.2, weight_unit="kg", weight_mode="total")
        soda = self.inventory.items[1]
        partial = batch.cost(StudioInventory([soda]))
        self.assertAlmostEqual(partial.total_cost, 0.5)
        self.assertAlmostEqual(partial.cost_per_kg_dry, 0.5 / 1.2)
        self.assertEqual(partial.unpriced_materials, ["Dry feldspar"])
        self.assertEqual(batch.cost(StudioInventory()), BatchCost({}, None, None, ["Dry feldspar", "Soda stock"]))
        soda.price_per_kg = 0
        free = batch.cost(StudioInventory([soda]))
        self.assertEqual(free, BatchCost({"Soda stock": 0}, 0, 0, ["Dry feldspar"]))

    def test_empty_batch_and_invalid_scale(self) -> None:
        self.lines.clear()
        self.assertEqual(self.batch().cost(self.inventory), BatchCost({}, None, None, []))
        with self.assertRaisesRegex(ValidationError, "no base ingredients"):
            self.batch(weight_amount=1, weight_unit="kg").cost(self.inventory)

    def test_nonpositive_lines_do_not_affect_cost(self) -> None:
        for amount in (0, -10):
            with self.subTest(amount=amount):
                self.lines[:] = [
                    StudioRecipeLine("Dry feldspar", {"Custer": 1.0}, 100, "base", "test"),
                    StudioRecipeLine("Soda stock", {"Soda Ash": 0.2}, amount, "addition", "test"),
                    StudioRecipeLine("Whiting", {"Whiting": 1.0}, amount, "addition", "test"),
                ]
                batch = self.batch(weight_amount=1000, weight_unit="g")
                self.assertEqual(batch.cost(self.inventory), BatchCost({"Dry feldspar": 5}, 5, 5, []))
                self.assertEqual(batch.cost(StudioInventory(self.inventory.items[1:])),
                                 BatchCost({}, None, None, ["Dry feldspar"]))


class PricingCliTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.studio = Studio.load(directory.name)
        self.studio.add_material("Custer")
        self.studio.add_material("Whiting")
        self.recipe = Path(directory.name) / "recipe.txt"
        self.recipe.write_text("Custer 75\nWhiting 25\n", encoding="utf-8")

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--studio", str(self.studio.state_dir), *args])
        return code, out.getvalue(), err.getvalue()

    def test_set_list_and_invalid_price(self) -> None:
        code, out, err = self.run_cli("studio", "price", "custer", "$2.00/lb")
        self.assertEqual(code, 0, err)
        self.assertIn("Price set for studio material: Custer", out)
        self.assertIn("price: $4.41/kg", self.run_cli("studio", "list")[1])
        for name, price, error in (
            ("Unknown", "2.00/kg", "Studio material not found"),
            ("Custer", "2.00/gal", "Unsupported price unit"),
        ):
            code, out, err = self.run_cli("studio", "price", name, price)
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn(error, err)
        self.assertIn("price: $4.41/kg", self.run_cli("studio", "list")[1])

    def test_batch_cost_visibility_and_warnings(self) -> None:
        args = ("batch", str(self.recipe), "--strict")
        code, out, err = self.run_cli(*args, "--weight", "1kg")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Batch cost:", out)
        code, out, err = self.run_cli(*args, "--weight", "1kg", "--cost")
        self.assertEqual(code, 0, err)
        self.assertIn("No ingredient prices available.", out)
        self.assertIn("Warning: unpriced materials: Custer, Whiting", out)
        self.studio.set_price("Custer", "4/kg")
        code, out, err = self.run_cli(*args, "--weight", "1kg")
        self.assertEqual(code, 0, err)
        for label in ("Batch cost:", "Custer: $3.00", "Priced subtotal: $3.00",
                      "Cost per kg dry: $3.00 (priced materials only)", "Warning: unpriced materials: Whiting"):
            self.assertIn(label, out)
        self.studio.set_price("Whiting", "1/kg")
        code, out, err = self.run_cli(*args, "--weight", "1kg")
        self.assertEqual(code, 0, err)
        self.assertIn("Whiting: $0.25", out)
        self.assertIn("Total: $3.25", out)
        self.assertNotIn("unpriced materials", out)
        code, out, err = self.run_cli(*args)
        self.assertEqual(code, 0, err)
        self.assertIn("Cost per kg dry: $3.25", out)
        self.assertIn("Use --weight or --anchor to calculate a batch total.", out)
        self.assertNotIn("Total:", out)

    def test_target_uses_studio_prices(self) -> None:
        self.recipe.write_text("Custer 100\n", encoding="utf-8")
        self.studio.set_price("Custer", "4/kg")
        code, out, err = self.run_cli("target", "--from", str(self.recipe), "--weight", "500g", "--max-materials", "1")
        self.assertEqual(code, 0, err)
        self.assertIn("Custer: $2.00", out)
        self.assertIn("Total: $2.00", out)
