import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from db import OxideDB
from ontology import OntologyCatalog
from state import MaterialMappings, StudioInventory
from umf import DatabaseError, Recipe, Studio, ValidationError, main


ROOT = Path(__file__).resolve().parents[1]


class IngredientResolverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = OxideDB.load(ROOT / "umf_data" / "data.csv")
        cls.catalog = OntologyCatalog.load(ROOT / "umf_data" / "ontology_catalog.json")

    def test_exact_studio_material_labels_stay_distinct(self) -> None:
        inventory = StudioInventory()
        inventory.add("Silica 200M", "Flint")
        inventory.add("Silica 325M", "Flint")
        resolver = Studio(ROOT, self.db, self.catalog, inventory, MaterialMappings())

        match_200 = resolver.resolve("Silica 200M", provider="generic")
        match_325 = resolver.resolve("Silica 325M", provider="generic")

        self.assertEqual(match_200.status, "exact_studio_material")
        self.assertEqual(match_200.matched_studio_material, "Silica 200M")
        self.assertEqual(match_325.status, "exact_studio_material")
        self.assertEqual(match_325.matched_studio_material, "Silica 325M")

    def test_generic_concept_stays_ambiguous_without_mapping(self) -> None:
        resolver = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())

        match = resolver.resolve("Potash Feldspar", provider="generic")

        self.assertEqual(match.status, "ambiguous_concept")
        self.assertEqual(match.matched_concept, "Potash Feldspar")
        self.assertIn("Custer", match.candidate_materials)
        self.assertIn("Mahavir", match.candidate_materials)

    def test_mapping_set_makes_resolution_deterministic(self) -> None:
        resolver = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())
        resolver.set_alias("Potash Feldspar", "Mahavir", save=False)

        match = resolver.resolve("Potash Feldspar", provider="generic")

        self.assertEqual(match.status, "mapped_material")
        self.assertEqual(match.matched_material, "Mahavir")

    def test_material_synonym_resolves_to_canonical_material(self) -> None:
        resolver = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())

        match = resolver.resolve("Edgar Plastic Kaolin", provider="generic")
        feldspar_match = resolver.resolve("F-4 Feldspar", provider="generic")

        self.assertEqual(match.status, "material_synonym")
        self.assertEqual(match.matched_material, "EPK")
        self.assertEqual(resolver.resolve("Esgar Plastic Kaolin", provider="generic").status, "unresolved")
        self.assertEqual(feldspar_match.status, "material_synonym")
        self.assertEqual(feldspar_match.matched_material, "Kona F-4 Feldspar")

    def test_studio_list_shows_material_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            studio = Studio.load(tmpdir)
            studio.add_material("Silica 325M", "Flint", notes="fine mesh")
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--studio", tmpdir, "studio", "list"]), 0)

        text = out.getvalue()
        self.assertIn("Silica 325M", text)
        self.assertIn("contributions: Flint=1", text)
        self.assertIn("notes: fine mesh", text)

    def test_cli_alias_persists_mapping_and_respects_explicit_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, tempfile.TemporaryDirectory() as other:
            with patch.dict(os.environ, {"UMF_STATE_DIR": tmpdir}), redirect_stdout(StringIO()):
                self.assertEqual(main(["studio", "alias", "Potash Feldspar", "Mahavir"]), 0)
                studio = Studio.load()
                match = studio.resolve("Potash Feldspar", provider="generic")
                self.assertEqual(main(["--studio", other, "studio", "alias", "Potash Feldspar", "Custer"]), 0)
                self.assertEqual(Studio.load(other).resolve("Potash Feldspar", provider="generic").matched_material, "Custer")
                self.assertEqual(main(["studio", "alias", "--remove", "Potash Feldspar"]), 0)
                self.assertEqual(Studio.load().mappings.items, [])

        self.assertEqual(match.status, "mapped_material")
        self.assertEqual(match.matched_material, "Mahavir")

    def test_stock_and_alias_edits_preserve_each_others_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            stock, aliases = Studio.load(tmpdir), Studio.load(tmpdir)
            stock.add_material("Custer")
            aliases.set_alias("Potash Feldspar", "Custer")
            saved = Studio.load(tmpdir)
            self.assertIsNotNone(saved.inventory.find_by_name("Custer"))
            self.assertEqual(saved.resolve("Potash Feldspar").matched_material, "Custer")

            stock.add_material("Whiting")
            self.assertTrue(aliases.remove_alias("Potash Feldspar"))
            aliases.set_alias("Potash Feldspar", "Mahavir")
            self.assertTrue(stock.remove_material("Custer"))
            saved = Studio.load(tmpdir)
            self.assertEqual([item.name for item in saved.inventory.items], ["Whiting"])
            self.assertEqual(saved.resolve("Potash Feldspar").matched_material, "Mahavir")

    def test_cli_inspect_reports_ambiguity_and_saves_unchanged_recipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "recipe.txt"
            source.write_text("100 Potash Feldspar\n", encoding="utf-8")
            saved = Path(tmpdir) / "source.json"
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--studio", tmpdir, "inspect", str(source), "--save", str(saved)]), 0)
            self.assertEqual(Recipe.load(saved), Recipe.load(source))

        text = out.getvalue()
        self.assertIn("status=ambiguous_concept", text)
        self.assertIn("concept=Potash Feldspar", text)

    def test_cli_studio_add_list_and_remove_blend(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cli = ["--studio", tmpdir, "studio"]
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main([*cli, "list"]), 0)
                self.assertIn("(none)", out.getvalue())
                self.assertEqual(main([*cli, "add", "Clay Blend", "--contains", "EPK=0.6", "OM4=0.4"]), 0)
                self.assertEqual(main([*cli, "list"]), 0)
                self.assertIn("contributions: EPK=0.6, OM4=0.4", out.getvalue())
                self.assertEqual(main([*cli, "remove", "Clay Blend"]), 0)
                self.assertEqual(main([*cli, "remove", "Clay Blend"]), 0)
                self.assertIn("(not in studio inventory)", out.getvalue())
            self.assertEqual(Studio.load(tmpdir).inventory.items, [])

    def test_cli_inspects_and_saves_before_reporting_unresolved_umf(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "glaze.txt"
            source.write_text("100 Unlisted Feldspar\n", encoding="utf-8")
            saved = Path(tmpdir) / "source.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(main(["--studio", tmpdir, "inspect", str(source), "--umf", "--save", str(saved)]), 2)
            self.assertEqual(Recipe.load(saved), Recipe.load(source))
            self.assertIn("resolution analysis:", stdout.getvalue())
            self.assertIn("status=unresolved", stdout.getvalue())
            self.assertIn("Saved source recipe:", stdout.getvalue())
            self.assertIn("ERROR: Cannot compute source UMF", stderr.getvalue())

    def test_cli_inspect_umf_uses_source_base_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "glaze.txt"
            source.write_text("100 Whiting\n+5 Unlisted Colorant\n", encoding="utf-8")
            stdout = StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(main(["--studio", tmpdir, "inspect", str(source), "--umf"]), 0)
            output = stdout.getvalue()
            self.assertIn("[addition] Unlisted Colorant", output)
            self.assertIn("Source UMF (additions excluded):", output)
            self.assertIn("Seger groups:", output)

    def test_invalid_studio_materials_raise_typed_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            studio = Studio.load(tmpdir)
            with self.assertRaises(DatabaseError):
                studio.add_material("Bag", material="Unknown")
            for contains in (["EPK=nan"], ["EPK=0.8", "OM4=0.4"], ["EPK"]):
                with self.subTest(contains=contains), self.assertRaises(ValidationError):
                    studio.add_material("Bag", contains=contains)
            stderr = StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(main(["--studio", tmpdir, "studio", "alias", "Incomplete"]), 2)
            self.assertIn("ERROR: Setting an alias requires", stderr.getvalue())
            self.assertEqual(studio.inventory.items, [])

    def test_redart_recipe_surfaces_real_world_ontology_gaps_without_guessing(self) -> None:
        recipe = Recipe.load(ROOT / "recipes" / "redart_test.source.json")
        resolver = Studio(ROOT, self.db, self.catalog, StudioInventory(), MaterialMappings())

        statuses = {line.original_name: match.status for line, match in resolver.inspect(recipe).resolutions}

        self.assertEqual(statuses["Soda Ash"], "exact_material")
        self.assertEqual(statuses["Kona F-4 Feldspar"], "exact_material")
        self.assertEqual(statuses["Nepheline Syenite"], "material_synonym")
        self.assertEqual(statuses["Edgar Plastic Kaolin"], "material_synonym")
        self.assertEqual(statuses["Kentucky Ball Clay (OM 4)"], "material_synonym")
        self.assertEqual(statuses["Cedar Heights Redart"], "material_synonym")
