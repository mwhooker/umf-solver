import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from recipe import SourceRecipeLine
from test_importer import DIGITALFIRE_FIXTURE, GLAZY_API_FIXTURE, GLAZY_PAGE_URL
from umf import Recipe, RecipeImportError, RecipeLibrary, Studio, ValidationError, main


def make_recipe(name: str = "Clear Base", **metadata) -> Recipe:
    return Recipe(name, "generic", "source.txt", [
        SourceRecipeLine(material, amount, "base", "generic", position)
        for position, (material, amount) in enumerate((("Custer", 40), ("Flint", 30), ("Whiting", 20), ("EPK", 10)))
    ], **metadata)


class RecipeMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "saved.json"

    def test_saved_metadata_round_trips(self) -> None:
        recipe = make_recipe(
            cone="05–04", atmosphere="Oxidation", surface="Satin", transparency="Opaque",
            tags=["test tile", "white"], notes="First coat.\nThen double dip.",
        )
        recipe.save(self.path)
        self.assertEqual(Recipe.load(self.path), recipe)

    def test_legacy_recipe_has_independent_empty_metadata_defaults(self) -> None:
        current = asdict(make_recipe())
        data = {key: current[key] for key in ("name", "source", "provider", "lines")}
        self.path.write_text(json.dumps(data), encoding="utf-8")
        loaded = Recipe.load(self.path)
        self.assertEqual(loaded, make_recipe())
        loaded.tags.append("trial")
        self.assertEqual(Recipe.load(self.path).tags, [])

    def test_wrong_metadata_types_raise_typed_errors_on_save_and_load(self) -> None:
        recipe = make_recipe()
        for key, value in [("cone", 6), ("atmosphere", []), ("surface", True), ("transparency", {}),
                           ("tags", "white"), ("tags", [1]), ("tags", None), ("notes", 0)]:
            with self.subTest(key=key, value=value):
                invalid = replace(recipe, **{key: value})
                with self.assertRaisesRegex(RecipeImportError, key):
                    invalid.save(self.path)
                self.path.write_text(json.dumps(asdict(invalid)), encoding="utf-8")
                with self.assertRaisesRegex(RecipeImportError, key):
                    Recipe.load(self.path)


class RecipeLibraryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.studio = Studio.load(self.state)
        self.library = self.studio.library

    def test_library_crud_is_persistent_and_scoped_to_studio(self) -> None:
        self.assertEqual(self.library.list(), [])
        self.assertFalse(self.library.directory.exists())
        original = make_recipe(cone="6", tags=["tested"])
        saved = self.library.save(original, name="  B / test  ")
        self.assertEqual(original.name, "Clear Base")
        self.assertEqual(saved.name, "B / test")
        self.library.save(make_recipe("a matte"))
        reloaded = RecipeLibrary(self.state)
        self.assertEqual(reloaded.get("b / TEST"), saved)
        self.assertEqual([recipe.name for recipe in reloaded.list()], ["a matte", "B / test"])
        self.assertEqual(len(list((self.state / "recipes").glob("*.json"))), 2)
        self.assertEqual(RecipeLibrary(self.state / "another-studio").list(), [])

        updated = reloaded.save(replace(saved, cone="10"), name="b / test")
        self.assertEqual(self.library.get("B / TEST"), updated)
        self.assertEqual(len(self.library.list()), 2)
        self.assertTrue(reloaded.remove("b / test"))
        self.assertFalse(reloaded.remove("b / test"))
        self.assertEqual([recipe.name for recipe in reloaded.list()], ["a matte"])
        with self.assertRaisesRegex(ValidationError, "Recipe not in library"):
            reloaded.get("b / test")

    def test_failed_replacement_preserves_existing_recipe_and_cleans_up(self) -> None:
        original = self.library.save(make_recipe(cone="6"))
        path, = self.library.directory.iterdir()

        def fail_after_partial_write(temporary_path: Path) -> None:
            self.assertEqual(temporary_path.parent, path.parent)
            self.assertNotEqual(temporary_path, path)
            temporary_path.write_text("{partial", encoding="utf-8")
            raise RecipeImportError("write failed")

        for failure in (
            patch.object(Recipe, "save", side_effect=fail_after_partial_write),
            patch("library.os.replace", side_effect=OSError("replace failed")),
        ):
            with failure, self.assertRaisesRegex(RecipeImportError, "failed"):
                self.library.save(replace(original, cone="10"))
            self.assertEqual(self.library.get("Clear Base"), original)
            self.assertEqual(list(self.library.directory.iterdir()), [path])

    def test_list_and_search_ignore_unmanaged_json_files(self) -> None:
        managed = self.library.save(make_recipe(cone="6"))
        export = make_recipe("Handmade Export", cone="6")
        export.save(self.library.directory / "handmade.json")
        export.save(self.library.directory / ("0" * 64 + ".json"))
        (self.library.directory / "not-a-recipe.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.library.list(), [managed])
        self.assertEqual(self.library.search(cone="6"), [managed])
        self.assertEqual(self.library.get(managed.name), managed)
        with self.assertRaisesRegex(ValidationError, "Recipe not in library"):
            self.library.get(export.name)

    def test_invalid_entries_raise_typed_errors(self) -> None:
        with self.assertRaisesRegex(ValidationError, "name cannot be empty"):
            self.library.save(make_recipe(), name=" ")
        with self.assertRaisesRegex(ValidationError, "no ingredients"):
            self.library.save(replace(make_recipe(), lines=[]))
        saved = self.library.save(make_recipe())
        path, = self.library.directory.glob("*.json")
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(RecipeImportError, "Cannot load source recipe"):
            self.library.get(saved.name)
        with self.assertRaisesRegex(RecipeImportError, "Cannot load source recipe"):
            self.library.list()

    def test_metadata_filters_combine_and_include_additions(self) -> None:
        clear = make_recipe("Clear", cone="Cone 6", atmosphere="Oxidation, Reduction", tags=["Clear", "Test Tile"])
        clear.lines.append(SourceRecipeLine("Red Iron Oxide", 1, "addition", "generic", 4))
        self.library.save(clear)
        self.library.save(make_recipe("Low Fire", cone="06", atmosphere="Oxidation", tags=["clear"]))
        self.library.save(make_recipe("Range", cone="5–6", atmosphere="Reduction"))
        self.library.save(make_recipe("No Metadata"))
        with patch.object(self.studio, "source_umf_summary", side_effect=AssertionError("unexpected chemistry")):
            self.assertEqual(self.library.search(cone="6", atmosphere=" reduction ", tag=["clear", "test  tile"],
                                                 material="red iron oxide"), [clear])
            self.assertEqual(self.library.search(cone="Cone 5-6")[0].name, "Range")
            self.assertEqual([recipe.name for recipe in self.library.search(tag="clear")], ["Clear", "Low Fire"])
            self.assertEqual(self.library.search(material="unknown"), [])
            self.assertEqual(self.library.search(), self.library.list())

    def test_chemistry_filters_use_source_base_and_exclude_unavailable_metrics(self) -> None:
        clear = make_recipe("Glossy", tags=["test"])
        clear.lines.append(SourceRecipeLine("Unresolved addition", 50, "addition", "generic", 4))
        unknown = replace(clear, name="Unknown", lines=[SourceRecipeLine("Unknown base", 1, "base", "generic", 0)])
        undefined = replace(clear, name="Undefined", lines=[SourceRecipeLine("Whiting", 1, "base", "generic", 0)])
        flux_free = replace(clear, name="Flux Free", lines=[SourceRecipeLine("Tin Oxide", 1, "base", "generic", 0)])
        for recipe in (clear, unknown, undefined, flux_free):
            self.library.save(recipe)

        self.assertEqual(self.library.search(stull="GLOSSY"), [clear])
        self.assertEqual(self.library.search(max_coe=40), [flux_free])
        self.assertEqual(self.library.search(min_coe=51, max_coe=52), [clear])
        self.assertEqual(self.library.search(min_ratio=9, max_ratio=10), [clear])
        self.assertEqual(self.library.search(min_ratio=10), [])
        self.assertEqual(self.library.search(max_ratio=9), [])
        self.assertEqual(self.library.search(min_coe=51, tag="missing"), [])
        _, _, metrics = self.studio.source_umf_summary(clear)
        self.assertEqual(RecipeLibrary(self.state).search(
            min_coe=metrics.coe, max_coe=metrics.coe, min_ratio=metrics.sio2_al2o3, max_ratio=metrics.sio2_al2o3,
        ), [clear])

    def test_invalid_chemistry_bounds_raise_typed_errors_even_when_empty(self) -> None:
        for filters, error in [
            ({"min_coe": float("nan")}, "COE bounds must be finite"),
            ({"max_ratio": float("inf")}, "ratio bounds must be finite"),
            ({"min_coe": 2, "max_coe": 1}, "Minimum COE cannot exceed"),
            ({"min_ratio": 2, "max_ratio": 1}, "Minimum ratio cannot exceed"),
        ]:
            with self.subTest(filters=filters), self.assertRaisesRegex(ValidationError, error):
                self.library.search(**filters)


class RecipeLibraryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)

    def run_library(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(["--studio", str(self.state), "library", *args])
        return result, stdout.getvalue(), stderr.getvalue()

    def test_cli_save_list_show_search_remove(self) -> None:
        self.assertEqual(self.run_library("list"), (0, "(no saved recipes)\n", ""))
        source = self.state / "glaze.txt"
        source.write_text("Imported name\n40 Custer\n30 Flint\n20 Whiting\n10 EPK\n", encoding="utf-8")
        self.assertEqual(self.run_library(
            "save", str(source), "--name", "Clear Base", "--cone", "6", "--atmosphere", "Oxidation",
            "--surface", "Glossy", "--transparency", "Transparent", "--tag", "clear", "--tag", "tested",
            "--notes", "Use two coats",
        ), (0, "Saved library recipe: Clear Base\n", ""))
        result, output, error = self.run_library("list")
        self.assertEqual((result, error), (0, ""))
        for text in ("Clear Base", "Glossy", "Transparent", "clear, tested"):
            self.assertIn(text, output)

        result, output, error = self.run_library("show", "clear base", "--umf")
        self.assertEqual((result, error), (0, ""))
        for text in ("Cone: 6", "Atmosphere: Oxidation", "Surface: Glossy", "Transparency: Transparent",
                     "Tags: clear, tested", "Notes: Use two coats", "[base] Custer", "Source UMF"):
            self.assertIn(text, output)

        result, output, error = self.run_library(
            "search", "--cone", "6", "--atmosphere", "oxidation", "--tag", "clear", "--tag", "tested",
            "--material", "flint", "--stull", "glossy", "--min-coe", "51", "--max-coe", "52",
            "--min-ratio", "9", "--max-ratio", "10",
        )
        self.assertEqual((result, error), (0, ""))
        self.assertIn("Clear Base", output)
        self.assertEqual(self.run_library("search", "--cone", "06"), (0, "(no matching recipes)\n", ""))
        self.assertEqual(self.run_library("remove", "Clear Base"), (0, "Removed library recipe: Clear Base\n", ""))
        self.assertEqual(self.run_library("remove", "Clear Base"), (0, "(not in recipe library) Clear Base\n", ""))
        result, output, error = self.run_library("show", "Clear Base")
        self.assertEqual((result, output), (2, ""))
        self.assertIn("ERROR: Recipe not in library: Clear Base", error)

    def test_cli_shows_metrics_when_base_umf_is_unavailable(self) -> None:
        library = Studio.load(self.state).library
        for role, reason in (("base", "no flux oxides"), ("addition", "no base ingredients")):
            with self.subTest(role=role):
                recipe = make_recipe("Tin Test")
                recipe.lines = [SourceRecipeLine("Tin Oxide", 100, role, "generic", 0)]
                library.save(recipe)
                result, output, error = self.run_library("show", "Tin Test", "--umf")
                self.assertEqual((result, error), (0, ""))
                self.assertIn(f"[{role}] Tin Oxide: 100", output)
                self.assertIn(f"Base UMF unavailable ({reason})", output)
                self.assertIn("Glaze metrics:", output)
                self.assertIn("Stull region", output)
                if role == "base":
                    self.assertIn("36.500000", output)

    def test_cli_saves_url_and_saved_recipe_sources(self) -> None:
        glazy = {**GLAZY_API_FIXTURE["data"], "tags": ["imported"], "surfaceTypeName": "Glossy"}
        with patch("importer._download_text", return_value=json.dumps(glazy)) as download:
            result, _, error = self.run_library("save", GLAZY_PAGE_URL, "--tag", "local", "--surface", "matte")
        self.assertEqual((result, error), (0, ""))
        download.assert_called_once_with(GLAZY_PAGE_URL)
        imported = Studio.load(self.state).library.get("Leach 4321 Celadon")
        self.assertEqual((imported.source, imported.cone, imported.surface, imported.tags),
                         (GLAZY_PAGE_URL, "10", "matte", ["imported", "local"]))

        digitalfire = "https://digitalfire.com/recipe/g1214m"
        with patch("importer._download_text", return_value=DIGITALFIRE_FIXTURE) as download:
            result, _, error = self.run_library("save", digitalfire, "--name", "Digitalfire")
        self.assertEqual((result, error), (0, ""))
        download.assert_called_once_with(digitalfire)
        self.assertEqual(Studio.load(self.state).library.get("Digitalfire").source, digitalfire)

        path = self.state / "recipe.json"
        imported.save(path)
        self.assertEqual(self.run_library("save", str(path), "--name", "JSON copy"),
                         (0, "Saved library recipe: JSON copy\n", ""))
        self.assertEqual(Studio.load(self.state).library.get("JSON copy"), replace(imported, name="JSON copy"))

    def test_cli_reports_invalid_bounds_and_import_errors(self) -> None:
        result, output, error = self.run_library("search", "--min-coe", "nan")
        self.assertEqual((result, output), (2, ""))
        self.assertIn("ERROR: COE bounds must be finite.", error)
        result, output, error = self.run_library("save", str(self.state / "missing.txt"))
        self.assertEqual((result, output), (2, ""))
        self.assertIn("ERROR:", error)
