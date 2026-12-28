import math
import unittest
from pathlib import Path

from batch import calculate_umf_metrics, seger_group_sums, umf_table_rows
from db import OxideDB
from errors import DatabaseError


class TestExpandedOxides(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = OxideDB.load(Path(__file__).resolve().parents[1] / "umf_data" / "data.csv")

    def test_molar_weights(self) -> None:
        expected = {
            "P2O5": 141.94, "ZrO2": 123.22, "SnO2": 150.71, "CoO": 74.93,
            "CuO": 79.55, "MnO": 70.94, "NiO": 74.69, "Cr2O3": 151.99,
        }
        self.assertEqual({oxide: self.db.mw[oxide] for oxide in expected}, expected)
        existing_recipe = self.db.oxide_moles_from_recipe({"Whiting": 100})
        self.assertTrue(expected.keys().isdisjoint(existing_recipe))

    def test_material_analyses_and_totals(self) -> None:
        expected = {
            "Bone Ash": {"CaO": 55.82, "P2O5": 42.39},
            "Zircopax": {"SiO2": 32.79, "ZrO2": 67.21},
            "Tin Oxide": {"SnO2": 100},
            "Cobalt Oxide": {"CoO": 93.35},
            "Cobalt Carbonate": {"CoO": 63},
            "Copper Oxide": {"CuO": 100},
            "Copper Carbonate": {"CuO": 64.40},
            "Manganese Dioxide": {"MnO": 81.60},
            "Manganese Carbonate": {"MnO": 61.71},
            "Nickel Oxide": {"NiO": 100},
            "Nickel Carbonate": {"NiO": 62.93},
            "Chrome Oxide": {"Cr2O3": 100},
        }
        for material, weights in expected.items():
            with self.subTest(material=material):
                moles = self.db.oxide_moles_from_recipe({material: 100})
                self.assertEqual(moles.keys(), weights.keys())
                for oxide, weight in weights.items():
                    self.assertAlmostEqual(moles[oxide], weight / self.db.mw[oxide])
                self.assertAlmostEqual(self.db.materials.loc[material, "Total"], sum(weights.values()))
                self.assertAlmostEqual(self.db.material_loi(material), 100 - sum(weights.values()))

    def test_expanded_groups_do_not_contribute_to_flux_unity(self) -> None:
        oxides = {
            "SiO2": 2, "P2O5": 0.1, "ZrO2": 0.2, "SnO2": 0.3,
            "CoO": 0.1, "CuO": 0.2, "MnO": 0.3, "NiO": 0.4, "Cr2O3": 0.5,
        }
        groups = seger_group_sums({**oxides, "Na2O": 0.25, "CaO": 0.75, "Al2O3": 0.4})
        self.assertEqual(groups, {"R2O": 0.25, "RO": 0.75, "R2O3": 0.4, "RO2": 2.6, "Other": 1.5})
        self.assertEqual(seger_group_sums({}), dict.fromkeys(groups, 0))

        base = {"Bone Ash": 10}
        _, flux = umf_table_rows(self.db, base)
        rows, expanded_flux = umf_table_rows(self.db, {**base, "Cobalt Oxide": 5, "Zircopax": 1})
        self.assertEqual(expanded_flux, flux)
        self.assertEqual({oxide for oxide, _, _ in rows}, {"SiO2", "CaO", "P2O5", "CoO", "ZrO2"})
        with self.assertRaisesRegex(DatabaseError, "Flux sum is zero"):
            umf_table_rows(self.db, {"Manganese Dioxide": 100})

    def test_coe_uses_roy_factors_without_guessing_missing_colorants(self) -> None:
        base = {"Bone Ash": 100, "Zircopax": 100, "Tin Oxide": 100}
        expected = 10 * (55.82 * 16.30 + 42.39 * 7.45 + 32.79 * 0.50 + 67.21 * 2.30 + 100 * 3.65) / 298.21
        self.assertAlmostEqual(calculate_umf_metrics(self.db, base).coe, expected)
        for material in ("Cobalt Oxide", "Copper Oxide", "Manganese Dioxide", "Nickel Oxide", "Chrome Oxide"):
            with self.subTest(material=material):
                self.assertTrue(math.isnan(calculate_umf_metrics(self.db, {**base, material: 1}).coe))
