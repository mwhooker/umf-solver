import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from umf import Recipe, RecipeImportError

ROOT = Path(__file__).resolve().parents[1]


DIGITALFIRE_FIXTURE = """<!doctype html>
<html>
<body>
<h1>G1214M - 20x5 Cone 6 Base Glossy Glaze</h1>
<div>
<?xml version="1.0"?>
<recipes version="1.0" encoding="UTF-8">
<recipe name="20x5 Cone 6 Base Glossy Glaze" id="37">
<recipelines>
<recipeline material="Wollastonite" amount="20.000"/>
<recipeline material="Ferro Frit 3134" amount="20.000"/>
<recipeline material="Custer Feldspar" amount="20.000"/>
<recipeline material="EPK" amount="20.000"/>
<recipeline material="Silica" amount="20.000"/>
</recipelines>
</recipe>
</recipes>
</div>
</body>
</html>
"""


GLAZY_TEXT_FIXTURE = """Leach 4321 Celadon

40 Potash Feldspar
30 Silica
20 Whiting
10 Kaolin

Added
1 Red Iron Oxide
"""

UNTITLED_TEXT_FIXTURE = """Soda Ash\t17.27
Kona F-4 Feldspar\t9.82
Nepheline Syenite\t40.91
Edgar Plastic Kaolin\t18.18
Kentucky Ball Clay (OM 4)\t13.82

additions
Cedar Heights Redart 6%
"""

LEGACY_CSV_FIXTURE = """material,parts
Soda Ash,17.27
Kona F-4 Feldspar,9.82
Nepheline Syenite,40.91
Edgar Plastic Kaolin,18.18
Kentucky Ball Clay (OM 4),13.82

Cedar Heights Redart,6
"""


class ImporterTests(unittest.TestCase):
    def test_url_is_passed_to_importer_unchanged(self) -> None:
        url = "https://digitalfire.com/recipe/g1214m"
        with patch("importer._download_text", return_value=DIGITALFIRE_FIXTURE) as download:
            recipe = Recipe.load(url)
        download.assert_called_once_with(url)
        self.assertEqual(recipe.source, url)
        self.assertTrue(recipe.base_lines)

    def test_missing_empty_or_malformed_sources_raise_import_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "recipe.json"
            with self.assertRaises(RecipeImportError):
                Recipe.load(path)
            for payload in ("{", '{"provider": "generic", "source": "test", "lines": []}'):
                path.write_text(payload, encoding="utf-8")
                with self.assertRaises(RecipeImportError):
                    Recipe.load(path)

    def test_unreadable_source_raises_import_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "recipe.json"
            path.write_text("{}", encoding="utf-8")
            denied = PermissionError("Permission denied")
            with patch.object(Path, "read_text", side_effect=denied):
                with self.assertRaises(RecipeImportError) as error:
                    Recipe.load(path)
            self.assertEqual(str(error.exception), f"Failed to read {path}: Permission denied")
            self.assertIs(error.exception.__cause__, denied)

    def test_import_digitalfire_preserves_source_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "digitalfire.html"
            path.write_text(DIGITALFIRE_FIXTURE, encoding="utf-8")
            recipe = Recipe.load(path)

        self.assertEqual(recipe.name, "20x5 Cone 6 Base Glossy Glaze")
        self.assertEqual(recipe.provider, "digitalfire")
        self.assertEqual([line.original_name for line in recipe.lines], [
            "Wollastonite",
            "Ferro Frit 3134",
            "Custer Feldspar",
            "EPK",
            "Silica",
        ])
        self.assertTrue(all(line.role == "base" for line in recipe.lines))

    def test_digitalfire_and_legacy_csv_reject_invalid_amounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "invalid.txt"
            for text in ('<recipeline material="Whiting" amount="bad"/>', "material,parts\nWhiting,bad\n"):
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    with self.assertRaisesRegex(RecipeImportError, "Invalid ingredient amount.*Whiting"):
                        Recipe.load(path)

    def test_import_glazy_text_preserves_base_and_addition_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "glazy.txt"
            path.write_text(GLAZY_TEXT_FIXTURE, encoding="utf-8")
            recipe = Recipe.load(path)

        self.assertEqual(recipe.name, "Leach 4321 Celadon")
        self.assertEqual(recipe.provider, "glazy")
        self.assertEqual([line.role for line in recipe.lines], ["base", "base", "base", "base", "addition"])
        self.assertEqual(recipe.lines[-1].original_name, "Red Iron Oxide")
        self.assertEqual(recipe.lines[-1].amount, 1.0)
        self.assertEqual(recipe.base_lines, recipe.lines[:-1])
        self.assertEqual(recipe.addition_lines, recipe.lines[-1:])

    def test_source_recipe_round_trips_as_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "glazy.txt"
            save_path = Path(tmpdir) / "recipe.json"
            path.write_text(GLAZY_TEXT_FIXTURE, encoding="utf-8")
            recipe = Recipe.load(path)
            recipe.save(save_path)
            loaded = Recipe.load(save_path)

        self.assertEqual(loaded.name, recipe.name)
        self.assertEqual(loaded.provider, recipe.provider)
        self.assertEqual([(line.original_name, line.role) for line in loaded.lines],
                         [(line.original_name, line.role) for line in recipe.lines])

    def test_saved_recipe_loads_without_json_suffix(self) -> None:
        recipe = Recipe.load(ROOT / "recipes" / "redart_test.source.json")
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "saved-formula"
            recipe.save(path)
            self.assertEqual(Recipe.load(path), recipe)

    def test_import_legacy_recipe_csv_preserves_additions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "md-shino.csv"
            path.write_text(LEGACY_CSV_FIXTURE, encoding="utf-8")
            recipe = Recipe.load(path)

        self.assertEqual(recipe.name, "md-shino")
        self.assertEqual([line.role for line in recipe.lines], ["base", "base", "base", "base", "base", "addition"])
        self.assertEqual(recipe.lines[-1].original_name, "Cedar Heights Redart")
        self.assertEqual(recipe.lines[-1].amount, 6.0)

    def test_import_legacy_recipe_csv_normalizes_headers(self) -> None:
        for header in ("Material,Parts", " mAtErIaL , PaRtS "):
            with self.subTest(header=header):
                with tempfile.TemporaryDirectory() as tmpdir:
                    path = Path(tmpdir) / "recipe.csv"
                    path.write_text(f"{header}\nCuster,100\n\nIron Oxide,2\n", encoding="utf-8")
                    recipe = Recipe.load(path)

                self.assertEqual(
                    [(line.original_name, line.amount, line.role) for line in recipe.lines],
                    [("Custer", 100.0, "base"), ("Iron Oxide", 2.0, "addition")],
                )

    def test_import_plain_text_leading_plus_marks_only_that_ingredient_as_addition(self) -> None:
        for line in ("+2 Red Iron Oxide", "+ 2 Red Iron Oxide", "+2% Red Iron Oxide",
                     "+ 2g Red Iron Oxide", "+2 grams Red Iron Oxide"):
            with self.subTest(line=line):
                with tempfile.TemporaryDirectory() as tmpdir:
                    path = Path(tmpdir) / "untitled.txt"
                    path.write_text(f"{line}\n100 Custer\n", encoding="utf-8")
                    recipe = Recipe.load(path)

                self.assertEqual(recipe.name, "untitled")
                self.assertEqual(
                    [(item.original_name, item.amount, item.role) for item in recipe.lines],
                    [("Red Iron Oxide", 2.0, "addition"), ("Custer", 100.0, "base")],
                )

    def test_import_plain_text_rejects_malformed_ingredient_lines(self) -> None:
        for line in ("Custer 1kg", "Custer 1 lb", "1oz Custer", "1 kg Custer",
                     "2 lb Silica", "5 oz Whiting", "Custer 1..2",
                     "+ 1/2 Red Iron Oxide", "+ Blue Celadon - Cone 5/6"):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "invalid.txt"
                path.write_text(f"100 Silica\n{line}\n", encoding="utf-8")
                with self.assertRaises(RecipeImportError) as error:
                    Recipe.load(path)

                self.assertIn(f"line 2: {line}", str(error.exception))

    def test_import_plain_text_preserves_cone_number_in_title(self) -> None:
        for title in ("Blue Celadon - Cone 5/6", "Shino - Cone 10", "Celadon Cone 5-6"):
            with self.subTest(title=title), tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "glaze.txt"
                path.write_text(f"{title}\n60 Custer\nSilica 40\n", encoding="utf-8")
                recipe = Recipe.load(path)

                self.assertEqual(recipe.name, title)
                self.assertEqual(
                    [(line.original_name, line.amount, line.role) for line in recipe.lines],
                    [("Custer", 60.0, "base"), ("Silica", 40.0, "base")],
                )

    def test_import_plain_text_without_title_uses_file_stem(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "md-shino.txt"
            path.write_text(UNTITLED_TEXT_FIXTURE, encoding="utf-8")
            recipe = Recipe.load(path)

        self.assertEqual(recipe.name, "md-shino")

    def test_manual_redart_fixture_preserves_base_and_addition_structure(self) -> None:
        recipe = Recipe.load(ROOT / "recipes" / "redart_test.source.json")

        self.assertEqual(recipe.name, "Redart Test")
        self.assertEqual(recipe.provider, "generic")
        self.assertEqual(len(recipe.lines), 6)
        self.assertEqual([line.role for line in recipe.lines[:5]], ["base"] * 5)
        self.assertEqual(recipe.lines[5].role, "addition")
        self.assertEqual(recipe.lines[5].original_name, "Cedar Heights Redart")
        self.assertAlmostEqual(sum(line.amount for line in recipe.lines if line.role == "base"), 100.0, places=6)
        self.assertAlmostEqual(sum(line.amount for line in recipe.lines if line.role == "addition"), 6.0, places=6)
