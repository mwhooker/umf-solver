import unittest
from pathlib import Path

from constants import DEFAULT_TARGETS, FLUXES_DEFAULT
from db import OxideDB
from ontology import OntologyCatalog, StudioRecipeLine
from recipe import SourceRecipeLine
from solver import solve_base_reformulation
from state import MaterialMappings, StudioInventory
from batch import parse_batch_quantity, parse_scale_target
from formatting import format_batch, format_text_table, format_umf_table
from studio import _source_recipe_materials
from umf import Batch, Recipe, ResolutionError, Studio


ROOT = Path(__file__).resolve().parents[1]


class RealWorldExampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = OxideDB.load(ROOT / "umf_data" / "data.csv")
        cls.catalog = OntologyCatalog.load(ROOT / "umf_data" / "ontology_catalog.json")

    def studio(self, inventory=None):
        return Studio(ROOT, self.db, self.catalog, inventory or StudioInventory(), MaterialMappings())

    def test_hamada_rust_umf_reference_still_matches_db(self) -> None:
        recipe = {
            "Custer": 77,
            "Flint": 0.1,
            "Whiting": 6.2,
            "EPK": 4.3,
            "Gerstley Borate": 12.4,
            "Iron Oxide, Red": 7.5,
        }
        moles = self.db.oxide_moles_from_recipe(recipe)
        umf, flux_moles = self.db.umf_from_moles(moles, FLUXES_DEFAULT)

        self.assertAlmostEqual(flux_moles, 0.267982, places=5)
        self.assertAlmostEqual(umf["SiO2"], 3.4845, places=3)
        self.assertAlmostEqual(umf["Al2O3"], 0.5465, places=3)

    def test_titania_and_baria_moles_use_correct_molar_weights(self) -> None:
        moles = self.db.oxide_moles_from_recipe({"Rutile": 100.0, "Barium Carb": 100.0})

        self.assertAlmostEqual(moles["TiO2"], 96.1 / 79.865)
        self.assertAlmostEqual(moles["BaO"], 77.89 / 153.326)

    def test_solver_first_resolution_rebalances_when_only_substitute_is_stocked(self) -> None:
        source_recipe = Recipe(
            name="Custer Swap",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine("Custer", 100.0, "base", "generic", 0),
                SourceRecipeLine("Red Iron Oxide", 5.0, "addition", "generic", 1),
            ],
        )
        inventory = StudioInventory()
        inventory.add("Mahavir Feldspar", "Mahavir")
        inventory.add("RIO", "Iron Oxide, Red")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
        )

        base_lines = [line for line in studio_recipe.lines if line.role == "base"]
        addition_lines = [line for line in studio_recipe.lines if line.role == "addition"]
        self.assertEqual(len(base_lines), 1)
        self.assertEqual(base_lines[0].material, "Mahavir")
        self.assertEqual(base_lines[0].derivation_reason, "umf_reformulation")
        self.assertAlmostEqual(base_lines[0].amount, 100.0, places=6)
        self.assertEqual(len(addition_lines), 1)
        self.assertEqual(addition_lines[0].name, "RIO")

    def test_render_requires_explicit_substitution_when_only_a_catalog_substitute_is_stocked(self) -> None:
        for source, substitute, stock in (
            ("Kona F-4 Feldspar", "Minspar", "Minspar Soda Spar"),
            ("Custer", "Mahavir", "Mahavir Feldspar"),
        ):
            with self.subTest(source=source):
                source_recipe = Recipe(
                    name=f"{source} Swap",
                    provider="generic",
                    source="test",
                    lines=[SourceRecipeLine(source, 100.0, "base", "generic", 0)],
                )
                inventory = StudioInventory()
                inventory.add(stock, substitute)

                with self.assertRaises(ResolutionError) as error:
                    self.studio(inventory).make_batch(
                        source_recipe, strict=True,
                    )

                self.assertIn(source, str(error.exception))
                self.assertIn("--swap", str(error.exception))
                self.assertIn("batch without --strict", str(error.exception))

                studio_recipe = self.studio(inventory).make_batch(
                    source_recipe, strict=True,
                    swaps={source: substitute},
                )

                self.assertEqual(len(studio_recipe.lines), 1)
                self.assertEqual(studio_recipe.lines[0].material, substitute)
                self.assertEqual(studio_recipe.lines[0].derivation_reason, f"forced_substitution:{source}")
                self.assertAlmostEqual(studio_recipe.lines[0].amount, 100.0, places=6)

    def test_kona_f4_solve_rebalances_to_minspar_when_only_substitute_is_stocked(self) -> None:
        source_recipe = Recipe(
            name="Kona F4 Swap",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Kona F-4 Feldspar", 100.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Minspar Soda Spar", "Minspar")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
        )

        self.assertEqual(len(studio_recipe.lines), 1)
        self.assertEqual(studio_recipe.lines[0].material, "Minspar")
        self.assertEqual(studio_recipe.lines[0].derivation_reason, "umf_reformulation")
        self.assertAlmostEqual(studio_recipe.lines[0].amount, 100.0, places=6)

    def test_same_concept_materials_do_not_auto_substitute_without_rule(self) -> None:
        source_recipe = Recipe(
            name="Mahavir Source",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Mahavir", 100.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Custer Bag", "Custer")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
        )

        self.assertEqual(studio_recipe.lines[0].material, "Custer")
        self.assertEqual(studio_recipe.lines[0].derivation_reason, "umf_reformulation")

    def test_recipe_resolve_requires_confirmation_for_generic_concept(self) -> None:
        source_recipe = Recipe(
            name="Generic Feldspar",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Potash Feldspar", 100.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Mahavir Feldspar", "Mahavir")

        with self.assertRaises(ResolutionError):
            self.studio(inventory).make_batch(
                source_recipe,
                max_materials=6,
            )

    def test_recipe_resolve_base_reformulation_preserves_additions(self) -> None:
        source_recipe = Recipe(
            name="Neph Reformulation",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine("Neph Sy", 35.0, "base", "generic", 0),
                SourceRecipeLine("Flint", 30.0, "base", "generic", 1),
                SourceRecipeLine("EPK", 20.0, "base", "generic", 2),
                SourceRecipeLine("Whiting", 15.0, "base", "generic", 3),
                SourceRecipeLine("Iron Oxide, Red", 5.0, "addition", "generic", 4),
            ],
        )
        inventory = StudioInventory()
        inventory.add("Mahavir Feldspar", "Mahavir")
        inventory.add("Minspar Soda Spar", "Minspar")
        inventory.add("Silica 325M", "Flint")
        inventory.add("EPK Kaolin", "EPK")
        inventory.add("Whiting 325M", "Whiting")
        inventory.add("RIO", "Iron Oxide, Red")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
        )

        addition_lines = [line for line in studio_recipe.lines if line.role == "addition"]
        base_lines = [line for line in studio_recipe.lines if line.role == "base"]
        self.assertEqual(len(addition_lines), 1)
        self.assertEqual(addition_lines[0].name, "RIO")
        self.assertEqual(addition_lines[0].amount, 5.0)
        self.assertTrue(all(line.material != "Iron Oxide, Red" for line in base_lines))
        self.assertTrue(any(line.derivation_reason == "umf_reformulation" for line in base_lines))

    def test_solve_rebalances_full_base_not_just_substituted_line(self) -> None:
        source_recipe = Recipe(
            name="MD Shino style",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine("Soda Ash", 17.27, "base", "generic", 0),
                SourceRecipeLine("Kona F-4 Feldspar", 9.82, "base", "generic", 1),
                SourceRecipeLine("Nepheline Syenite", 40.91, "base", "generic", 2),
                SourceRecipeLine("Edgar Plastic Kaolin", 18.18, "base", "generic", 3),
                SourceRecipeLine("OM4", 13.82, "base", "generic", 4),
                SourceRecipeLine("Red Art", 6.0, "addition", "generic", 5),
            ],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash", "Soda Ash")
        inventory.add("Minspar", "Minspar")
        inventory.add("Nepheline Syenite", "Neph Sy")
        inventory.add("EPK", "EPK")
        inventory.add("OM4", "OM4")
        inventory.add("Red Art", "Red Art")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
        )

        base_amounts = {line.material: line.amount for line in studio_recipe.lines if line.role == "base"}
        self.assertIn("Minspar", base_amounts)
        self.assertNotAlmostEqual(base_amounts["Soda Ash"], 17.27, places=2)
        self.assertNotAlmostEqual(base_amounts["Minspar"], 9.82, places=2)
        self.assertAlmostEqual(sum(base_amounts.values()), 100.0, places=6)

    def test_render_can_force_material_substitution(self) -> None:
        source_recipe = Recipe(
            name="Forced kaolin",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Edgar Plastic Kaolin", 18.18, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("EPK", "EPK")
        inventory.add("Ione", "Ione Kaolin")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            strict=True,
            swaps={"EPK": "Ione Kaolin"},
        )

        self.assertEqual(len(studio_recipe.lines), 1)
        self.assertEqual(studio_recipe.lines[0].material, "Ione Kaolin")
        self.assertEqual(studio_recipe.lines[0].derivation_reason, "forced_substitution:EPK")

    def test_scale_recipe_lines_uses_total_recipe_weight(self) -> None:
        inventory = StudioInventory()
        inventory.add("Soda Ash", "Soda Ash")
        inventory.add("Red Art", "Red Art")
        studio_recipe = self.studio(inventory).make_batch(
            Recipe(
                name="Scale test",
                provider="generic",
                source="test",
                lines=[
                    SourceRecipeLine("Soda Ash", 100.0, "base", "generic", 0),
                    SourceRecipeLine("Red Art", 6.0, "addition", "generic", 1),
                ],
            ),
            strict=True,
            weight="1060g",
            weight_mode="total",
        )

        scaled = studio_recipe.scaled_lines()
        amounts = {line.material: amount for line, amount in scaled}
        self.assertAlmostEqual(amounts["Soda Ash"], 1000.0, places=6)
        self.assertAlmostEqual(amounts["Red Art"], 60.0, places=6)

    def test_parse_batch_quantity_accepts_compact_and_spaced_units(self) -> None:
        self.assertEqual(parse_batch_quantity("100oz"), (100.0, "oz"))
        self.assertEqual(parse_batch_quantity("100 oz"), (100.0, "oz"))
        self.assertEqual(parse_batch_quantity("1.5kg"), (1.5, "kg"))

    def test_parse_scale_target_accepts_name_equals_quantity(self) -> None:
        self.assertEqual(parse_scale_target("Soda Ash Solution 15%=100g"), ("Soda Ash Solution 15%", 100.0, "g"))

    def test_print_studio_recipe_rounds_line_amounts_to_two_decimals(self) -> None:
        studio_recipe = Batch(
            mode="strict",
            name="Round test",
            provider="generic",
            source="test",
            lines=[
                StudioRecipeLine("Soda Ash", {"Soda Ash": 1.0}, 16.2925, "base", "exact_studio_material"),
                StudioRecipeLine("Red Art", {"Red Art": 1.0}, 5.66038, "addition", "material_synonym"),
            ],
        )

        output = format_batch(studio_recipe)

        lines = output.splitlines()
        self.assertTrue(lines[4].startswith("role"))
        self.assertIn("name", lines[4])
        self.assertIn("amount", lines[4])
        self.assertIn("contributions", lines[4])
        self.assertIn("reason", lines[4])
        self.assertIn("Soda Ash", lines[5])
        self.assertIn("16.29", lines[5])
        self.assertIn("parts", lines[5])
        self.assertIn("Soda Ash=1", lines[5])
        self.assertIn("exact_studio_material", lines[5])
        self.assertIn("Red Art", lines[6])
        self.assertIn("5.66", lines[6])
        self.assertIn("material_synonym", lines[6])

    def test_print_studio_recipe_sorts_lines_by_name(self) -> None:
        studio_recipe = Batch(
            mode="strict",
            name="Sort test",
            provider="generic",
            source="test",
            lines=[
                StudioRecipeLine("Zulu", {"Zulu": 1.0}, 1.0, "base", "test"),
                StudioRecipeLine("Alpha", {"Alpha": 1.0}, 1.0, "base", "test"),
                StudioRecipeLine("Beta", {"Beta": 1.0}, 1.0, "addition", "test"),
            ],
        )

        output = format_batch(studio_recipe)

        lines = [
            line for line in output.splitlines()
            if line.startswith("addition") or line.startswith("base")
        ]
        self.assertIn("Alpha", lines[0])
        self.assertIn("Zulu", lines[1])
        self.assertIn("Beta", lines[2])

    def test_print_text_table_uses_fixed_width_columns(self) -> None:
        output = format_text_table(
            ["oxide", "moles", "umf"],
            [
                ["Na2O", "0.240085", "0.868170"],
                ["K2O", "0.028259", "0.102186"],
            ],
        )

        lines = output.splitlines()
        self.assertEqual(lines[0], "oxide   moles     umf")
        self.assertEqual(lines[1], "Na2O    0.240085  0.868170")
        self.assertEqual(lines[2], "K2O     0.028259  0.102186")

    def test_render_converts_dry_requirement_to_solution_stock_amount(self) -> None:
        source_recipe = Recipe(
            name="Soda ash solution",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Soda Ash", 18.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash Solution 18%", contributions={"Soda Ash": 0.18})

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            strict=True,
        )

        self.assertEqual(len(studio_recipe.lines), 1)
        self.assertEqual(studio_recipe.lines[0].name, "Soda Ash Solution 18%")
        self.assertAlmostEqual(studio_recipe.lines[0].amount, 100.0, places=6)
        self.assertAlmostEqual(studio_recipe.materials()["Soda Ash"], 18.0, places=6)

    def test_solve_can_batch_with_single_material_solution_stock(self) -> None:
        source_recipe = Recipe(
            name="Soda ash solution solve",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Soda Ash", 18.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash Solution 18%", contributions={"Soda Ash": 0.18})

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=2,
        )

        self.assertEqual(len(studio_recipe.lines), 1)
        self.assertEqual(studio_recipe.lines[0].name, "Soda Ash Solution 18%")
        self.assertAlmostEqual(studio_recipe.lines[0].amount, 100.0, places=6)
        self.assertAlmostEqual(studio_recipe.materials()["Soda Ash"], 18.0, places=6)

    def test_canonical_soda_ash_amount_is_dry_even_with_same_named_solution(self) -> None:
        source_recipe = Recipe(
            name="Soda Ash",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Soda Ash", 18.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash", contributions={"Soda Ash": 0.18})
        inventory.add("Soda Ash Bag", "Soda Ash")

        for strict in (True, False):
            with self.subTest(strict=strict):
                studio_recipe = self.studio(inventory).make_batch(source_recipe, strict=strict, max_materials=2)
                self.assertEqual(len(studio_recipe.lines), 1)
                self.assertEqual(studio_recipe.lines[0].name, "Soda Ash")
                self.assertAlmostEqual(studio_recipe.lines[0].amount, 100.0)
                self.assertAlmostEqual(studio_recipe.materials()["Soda Ash"], 18.0)

    def test_solve_prefers_same_named_solution_stock_for_addition(self) -> None:
        source_recipe = Recipe(
            name="Soda Ash Addition",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine("Custer", 100.0, "base", "generic", 0),
                SourceRecipeLine("Soda Ash", 18.0, "addition", "generic", 1),
            ],
        )
        inventory = StudioInventory()
        inventory.add("Custer", "Custer")
        inventory.add("Soda Ash", contributions={"Soda Ash": 0.18})
        inventory.add("Soda Ash Bag", "Soda Ash")

        studio_recipe = self.studio(inventory).make_batch(source_recipe, max_materials=2)

        additions = [line for line in studio_recipe.lines if line.role == "addition"]
        self.assertEqual(len(additions), 1)
        self.assertEqual(additions[0].name, "Soda Ash")
        self.assertAlmostEqual(additions[0].amount, 100.0)
        self.assertAlmostEqual(studio_recipe.materials(role="addition")["Soda Ash"], 18.0)

    def test_scale_recipe_lines_can_anchor_on_solution_stock_amount(self) -> None:
        source_recipe = Recipe(
            name="Soda ash solution solve",
            provider="generic",
            source="test",
            lines=[SourceRecipeLine("Soda Ash", 18.0, "base", "generic", 0)],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash Solution 15%", contributions={"Soda Ash": 0.15})

        for anchor in ("Soda Ash Solution 15%", "sOdA aSH sOLUTION 15%"):
            with self.subTest(anchor=anchor):
                studio_recipe = self.studio(inventory).make_batch(source_recipe, max_materials=2, anchor=f"{anchor}=100g")
                scaled = studio_recipe.scaled_lines()
                self.assertEqual(len(scaled), 1)
                self.assertAlmostEqual(scaled[0][1], 100.0, places=6)

        scaled_recipe = Batch(
            mode="strict",
            name=studio_recipe.name,
            provider=studio_recipe.provider,
            source=studio_recipe.source,
            lines=[
                StudioRecipeLine(
                    scaled[0][0].name,
                    scaled[0][0].contributions,
                    scaled[0][1],
                    scaled[0][0].role,
                    scaled[0][0].derivation_reason,
                )
            ],
        )
        self.assertAlmostEqual(scaled_recipe.materials()["Soda Ash"], 15.0, places=6)

    def test_solve_can_force_material_substitution(self) -> None:
        source_recipe = Recipe(
            name="Forced kaolin",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine("Soda Ash", 17.27, "base", "generic", 0),
                SourceRecipeLine("Kona F-4 Feldspar", 9.82, "base", "generic", 1),
                SourceRecipeLine("Nepheline Syenite", 40.91, "base", "generic", 2),
                SourceRecipeLine("Edgar Plastic Kaolin", 18.18, "base", "generic", 3),
                SourceRecipeLine("OM4", 13.82, "base", "generic", 4),
            ],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash", "Soda Ash")
        inventory.add("Minspar", "Minspar")
        inventory.add("Nepheline Syenite", "Neph Sy")
        inventory.add("EPK", "EPK")
        inventory.add("Ione", "Ione Kaolin")
        inventory.add("OM4", "OM4")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
            swaps={"EPK": "Ione Kaolin"},
        )

        base_amounts = {line.material: line.amount for line in studio_recipe.lines if line.role == "base"}
        self.assertIn("Ione Kaolin", base_amounts)
        self.assertNotIn("EPK", base_amounts)

    def test_solve_forced_substitution_appears_even_when_other_materials_are_stocked(self) -> None:
        source_recipe = Recipe(
            name="Forced kona replacement",
            provider="generic",
            source="test",
            lines=[
                SourceRecipeLine("Soda Ash", 17.27, "base", "generic", 0),
                SourceRecipeLine("Kona F-4 Feldspar", 9.82, "base", "generic", 1),
                SourceRecipeLine("Nepheline Syenite", 40.91, "base", "generic", 2),
                SourceRecipeLine("Edgar Plastic Kaolin", 18.18, "base", "generic", 3),
                SourceRecipeLine("OM4", 13.82, "base", "generic", 4),
            ],
        )
        inventory = StudioInventory()
        inventory.add("Soda Ash", "Soda Ash")
        inventory.add("Minspar", "Minspar")
        inventory.add("Nepheline Syenite", "Neph Sy")
        inventory.add("EPK", "EPK")
        inventory.add("Ione", "Ione Kaolin")
        inventory.add("OM4", "OM4")

        studio_recipe = self.studio(inventory).make_batch(
            source_recipe,
            max_materials=6,
            swaps={"Kona F-4 Feldspar": "Ione Kaolin"},
        )

        base_amounts = {line.material: line.amount for line in studio_recipe.lines if line.role == "base"}
        self.assertIn("Ione Kaolin", base_amounts)

    def test_source_recipe_materials_can_compute_imported_recipe_umf_inputs(self) -> None:
        recipe = Recipe.load(ROOT / "recipes" / "redart_test.source.json")
        studio = self.studio()
        materials, unresolved = _source_recipe_materials(studio.resolver, recipe)

        self.assertEqual(unresolved, [])
        self.assertAlmostEqual(materials["Soda Ash"], 17.27, places=6)
        self.assertAlmostEqual(materials["Kona F-4 Feldspar"], 9.82, places=6)
        self.assertAlmostEqual(materials["Neph Sy"], 40.91, places=6)
        self.assertAlmostEqual(materials["EPK"], 18.18, places=6)
        self.assertAlmostEqual(materials["OM4"], 13.82, places=6)
        self.assertNotIn("Red Art", materials)

    def test_print_source_umf_ignores_known_and_unknown_additions(self) -> None:
        base = SourceRecipeLine("Custer", 100.0, "base", "generic", 0)
        additions = [
            SourceRecipeLine("Red Art", 6.0, "addition", "generic", 1),
            SourceRecipeLine("Unlisted Colorant", 2.0, "addition", "generic", 2),
        ]
        outputs = []
        for lines in ([base], [base, *additions], additions):
            recipe = Recipe(name="Source UMF", provider="generic", source="test", lines=lines)
            inspection = self.studio().inspect(recipe, include_umf=True)
            outputs.append(format_umf_table(
                "Source UMF (additions excluded):", inspection.source_umf_rows, inspection.source_flux_moles
            ) if inspection.source_umf_rows is not None else "")

        self.assertIn("Source UMF (additions excluded):", outputs[0])
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[2], "")

    def test_solver_preserves_base_mass(self) -> None:
        solved = solve_base_reformulation(
            db=self.db,
            target_base_materials={"Neph Sy": 35.0, "Flint": 30.0, "EPK": 20.0, "Whiting": 15.0},
            fixed_base_materials={"Flint": 30.0, "EPK": 20.0, "Whiting": 15.0},
            available_materials=["Mahavir", "Minspar", "Flint", "EPK", "Whiting"],
            max_materials=5,
            targets=DEFAULT_TARGETS,
            fluxes=FLUXES_DEFAULT,
        )
        self.assertAlmostEqual(sum(solved.values()), 100.0, places=6)
        self.assertNotIn("Neph Sy", solved)

    def test_redart_fixture_cannot_resolve_until_missing_canonical_materials_exist(self) -> None:
        recipe = Recipe.load(ROOT / "recipes" / "redart_test.source.json")
        inventory = StudioInventory()
        inventory.add("Soda Ash", "Soda Ash")
        inventory.add("Kona F-4 Bag", "Kona F-4 Feldspar")
        inventory.add("Neph Sy", "Neph Sy")
        inventory.add("EPK", "EPK")

        with self.assertRaises(ResolutionError):
            self.studio(inventory).make_batch(
                recipe,
                strict=True,
            )

    def test_redart_fixture_solve_cannot_resolve_until_missing_canonical_materials_exist(self) -> None:
        recipe = Recipe.load(ROOT / "recipes" / "redart_test.source.json")
        inventory = StudioInventory()
        inventory.add("Soda Ash", "Soda Ash")
        inventory.add("Kona F-4 Bag", "Kona F-4 Feldspar")
        inventory.add("Neph Sy", "Neph Sy")
        inventory.add("EPK", "EPK")

        with self.assertRaises(ResolutionError):
            self.studio(inventory).make_batch(
                recipe,
                max_materials=6,
            )
