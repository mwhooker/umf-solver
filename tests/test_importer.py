import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from io import StringIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import DEFAULT, patch

from cli import main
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

GLAZY_API_URL = "https://api.glazy.org/api/recipes/3262"
GLAZY_PAGE_URL = "https://glazy.org/recipes/3262"
GLAZY_PAGE_FIXTURE = """<!doctype html>
<html lang="en">
<head><title>Leach 4321 +1% Red Iron Oxide | Glazy</title></head>
<body>
<main>
  <h1>Leach 4321 +1% Red Iron <span>Oxide</span></h1>
  <section>
    <h2>Recipe</h2>
    <table>
      <thead><tr><th scope="col">Material</th><th scope="col">Amount</th></tr></thead>
      <tbody>
        <tr><td><a href="/materials/1">Potash Feldspar (Zheng Yi SK7)</a></td><td>40.00</td></tr>
        <tr><td><a href="/materials/2">Silica</a></td><td>30.00</td></tr>
        <tr><td><a href="/materials/3">Whiting</a></td><td>20.00</td></tr>
        <tr><td><a href="/materials/4">Kaolin</a></td><td>10.00</td></tr>
        <tr><th>Total Base</th><td>100.00</td></tr>
        <tr><td><a href="/materials/5">Red Iron Oxide</a></td><td>1.00</td></tr>
      </tbody>
      <tfoot><tr><th>Total</th><td>101.00</td></tr></tfoot>
    </table>
  </section>
  <section><h2>Analysis</h2>
    <table><thead><tr><th>Oxide</th><th>Amount</th></tr></thead>
    <tr><td>SiO<sub>2</sub></td><td>4.0</td></tr></table>
  </section>
</main>
</body>
</html>
"""

GLAZY_BASE_ONLY_FIXTURE = """<!doctype html>
<title>Clear Base &amp; Test | Glazy</title>
<table>
  <thead><tr><th>Material</th><th>Amount</th></tr></thead>
  <tbody>
    <tr><td><a href="/materials/2">Silica</a></td><td>75.00</td></tr>
    <tr><td><a href="/materials/3">Whiting</a></td><td>25.00</td></tr>
  </tbody>
  <tfoot><tr><th>Total</th><td>100.00</td></tr></tfoot>
</table>
"""

GLAZY_API_FIXTURE = {
    "data": {
        "id": 3262,
        "name": "  Leach 4321  Celadon ",
        "fromOrtonConeName": "10",
        "materialComponents": [
            {"percentageAmount": "40.0000", "isAdditional": False, "material": {"name": "Custer Feldspar"}},
            {"percentageAmount": "30.0000", "isAdditional": False, "material": {"name": "Silica"}},
            {"percentageAmount": "20.0000", "isAdditional": False, "material": {"name": "Whiting"}},
            {"percentageAmount": "10.0000", "isAdditional": False, "material": {"name": "EPK"}},
            {"percentageAmount": "1.0000", "isAdditional": True, "material": {"name": "Red Iron Oxide"}},
        ],
    },
}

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

    def test_glazy_recipe_page_accepts_json_and_preserves_source_recipe(self) -> None:
        for url in ("https://glazy.org/recipes/3262", "http://www.glazy.org/recipes/3262/?view=recipe#materials"):
            with self.subTest(url=url):
                with patch("importer._download_text", return_value=json.dumps(GLAZY_API_FIXTURE)) as download:
                    recipe = Recipe.load(url)
                download.assert_called_once_with(GLAZY_PAGE_URL)
                self.assertEqual((recipe.name, recipe.provider, recipe.source), ("Leach 4321 Celadon", "glazy", url))
                self.assertEqual(
                    [(line.original_name, line.amount, line.role, line.provider, line.order) for line in recipe.lines],
                    [
                        ("Custer Feldspar", 40.0, "base", "glazy", 0),
                        ("Silica", 30.0, "base", "glazy", 1),
                        ("Whiting", 20.0, "base", "glazy", 2),
                        ("EPK", 10.0, "base", "glazy", 3),
                        ("Red Iron Oxide", 1.0, "addition", "glazy", 4),
                    ],
                )

    def test_glazy_recipe_page_uses_rendered_table_and_preserves_roles(self) -> None:
        url = "http://www.glazy.org/recipes/3262/?view=recipe#materials"
        with patch("importer._download_text", return_value=GLAZY_PAGE_FIXTURE) as download:
            recipe = Recipe.load(url)
        download.assert_called_once_with(GLAZY_PAGE_URL)
        self.assertEqual((recipe.name, recipe.provider, recipe.source), ("Leach 4321 +1% Red Iron Oxide", "glazy", url))
        self.assertEqual(
            [(line.original_name, line.amount, line.role, line.provider, line.order) for line in recipe.lines],
            [
                ("Potash Feldspar (Zheng Yi SK7)", 40.0, "base", "glazy", 0),
                ("Silica", 30.0, "base", "glazy", 1),
                ("Whiting", 20.0, "base", "glazy", 2),
                ("Kaolin", 10.0, "base", "glazy", 3),
                ("Red Iron Oxide", 1.0, "addition", "glazy", 4),
            ],
        )

    def test_glazy_recipe_page_without_additions_or_heading(self) -> None:
        url = "https://glazy.org/recipes/100"
        for html, title in (
            (GLAZY_BASE_ONLY_FIXTURE, "Clear Base & Test"),
            (GLAZY_BASE_ONLY_FIXTURE.replace("<title>Clear Base &amp; Test | Glazy</title>", ""), "Glazy Recipe 100"),
        ):
            with self.subTest(title=title):
                with patch("importer._download_text", return_value=html):
                    recipe = Recipe.load(url)
                self.assertEqual(recipe.name, title)
                self.assertEqual([(line.original_name, line.amount) for line in recipe.base_lines], [
                    ("Silica", 75.0), ("Whiting", 25.0),
                ])
                self.assertEqual(recipe.addition_lines, [])
                self.assertEqual(
                    (recipe.cone, recipe.atmosphere, recipe.surface, recipe.transparency, recipe.tags, recipe.notes),
                    (None, None, None, None, [], None),
                )

    def test_glazy_recipe_page_imports_firing_metadata(self) -> None:
        metadata = """
        <dl>
          <dt>Firing Range</dt><dd>Cone 9–10</dd>
          <dt>Atmosphere:</dt><dd><span>Reduction</span></dd>
        </dl>
        <table>
          <tr><th>Surface</th><td>Glossy</td></tr>
          <tr><th>Transparency</th><td>Transparent</td></tr>
        </table>
        <div><strong>Tags:</strong> <a>Celadon</a>, <a>test tile</a></div>
        <p><strong>Description:</strong> Pale green &amp; blue on <em>porcelain</em>.</p>
        """
        html = GLAZY_PAGE_FIXTURE.replace("</main>", metadata + "</main>")
        with patch("importer._download_text", return_value=html):
            recipe = Recipe.load(GLAZY_PAGE_URL)
        self.assertEqual((recipe.cone, recipe.atmosphere), ("Cone 9–10", "Reduction"))
        self.assertEqual((recipe.surface, recipe.transparency), ("Glossy", "Transparent"))
        self.assertEqual(recipe.tags, ["Celadon", "test tile"])
        self.assertEqual(recipe.notes, "Pale green & blue on porcelain.")
        self.assertEqual(len(recipe.base_lines), 4)
        self.assertEqual(len(recipe.addition_lines), 1)

    def test_glazy_api_imports_firing_metadata(self) -> None:
        payload = {**GLAZY_API_FIXTURE["data"],
                   "fromOrtonConeName": "05", "toOrtonConeName": "04",
                   "atmospheres": [{"name": "Oxidation"}, "Reduction", None],
                   "surfaceTypeName": "Glossy", "transparencyTypeName": "Transparent",
                   "tags": ["test tile", {"name": "Celadon"}, {}],
                   "description": "<p>Pale green &amp; blue.</p>"}
        with patch("importer._download_text", return_value=json.dumps({"data": payload})):
            recipe = Recipe.load(GLAZY_API_URL)
        self.assertEqual((recipe.cone, recipe.atmosphere), ("05–04", "Oxidation, Reduction"))
        self.assertEqual((recipe.surface, recipe.transparency), ("Glossy", "Transparent"))
        self.assertEqual(recipe.tags, ["test tile", "Celadon"])
        self.assertEqual(recipe.notes, "Pale green & blue.")

    def test_glazy_recipe_page_imports_compact_header_badges_and_description(self) -> None:
        header = (
            "<h1>Celadon</h1>"
            "<div><span>8-10</span><span>Reduction</span><span>Testing</span></div>"
            "<div><span>Surface:</span><b>Glossy</b><span>Transparency:</span><b>Transparent</b></div>"
            "<p>Pale green on <i>porcelain</i>.</p>"
        )
        with patch("importer._download_text", return_value=header + GLAZY_BASE_ONLY_FIXTURE):
            recipe = Recipe.load(GLAZY_PAGE_URL)
        self.assertEqual((recipe.cone, recipe.atmosphere), ("8-10", "Reduction"))
        self.assertEqual((recipe.surface, recipe.transparency), ("Glossy", "Transparent"))
        self.assertEqual(recipe.notes, "Pale green on porcelain.")

    def test_glazy_api_ignores_invalid_optional_metadata(self) -> None:
        payload = {**GLAZY_API_FIXTURE["data"], "fromOrtonConeName": {}, "toOrtonConeName": 6,
                   "atmospheres": 2, "surfaceTypeName": False, "transparencyTypeName": [],
                   "tags": {"id": 1}, "description": {"id": 2}}
        with patch("importer._download_text", return_value=json.dumps(payload)):
            recipe = Recipe.load(GLAZY_API_URL)
        self.assertEqual(recipe.cone, "6")
        self.assertEqual((recipe.atmosphere, recipe.surface, recipe.transparency, recipe.tags, recipe.notes),
                         (None, None, None, [], None))

    def test_glazy_recipe_page_keeps_unlabeled_description_without_finish_metadata(self) -> None:
        html = (
            "<h1>Test Glaze</h1><p>Apply on <em>stoneware</em>.</p><p>Test two coats.</p>"
            + GLAZY_BASE_ONLY_FIXTURE + "<p>Unrelated text after the recipe table.</p>"
        )
        with patch("importer._download_text", return_value=html):
            recipe = Recipe.load(GLAZY_PAGE_URL)
        self.assertEqual((recipe.surface, recipe.transparency), (None, None))
        self.assertEqual(recipe.notes, "Apply on stoneware.\n\nTest two coats.")

    def test_glazy_recipe_page_reports_missing_or_invalid_ingredients(self) -> None:
        for html, message in (
            ("<title>Unavailable</title><table><tr><th>Oxide</th><th>Amount</th></tr></table>", "No recipe table"),
            (GLAZY_BASE_ONLY_FIXTURE.replace("<tbody>", "<!--").replace("</tbody>", "-->"), "No recipe ingredients"),
            (GLAZY_BASE_ONLY_FIXTURE.replace(">Silica<", "><"), "Missing material name"),
            (GLAZY_BASE_ONLY_FIXTURE.replace("75.00", "not a number"), "Invalid ingredient amount.*Silica"),
            (GLAZY_BASE_ONLY_FIXTURE.replace("75.00", "NaN"), "Invalid ingredient amount.*Silica"),
            (GLAZY_BASE_ONLY_FIXTURE.replace("75.00", "0"), "Invalid ingredient amount.*Silica"),
        ):
            with self.subTest(message=message):
                with patch("importer._download_text", return_value=html):
                    with self.assertRaisesRegex(RecipeImportError, message):
                        Recipe.load(GLAZY_PAGE_URL)

    def test_retired_glazy_api_falls_back_to_page_and_preserves_original_url(self) -> None:
        failure = HTTPError(GLAZY_API_URL, 404, "Not Found", None, None)
        with patch("importer.urllib.request.urlopen", side_effect=[failure, DEFAULT]) as download:
            response = download.return_value.__enter__.return_value
            response.headers.get_content_charset.return_value = "utf-8"
            response.read.return_value = GLAZY_PAGE_FIXTURE.encode("utf-8")
            recipe = Recipe.load(GLAZY_API_URL)
        self.assertEqual([entry.args[0].full_url for entry in download.call_args_list], [GLAZY_API_URL, GLAZY_PAGE_URL])
        self.assertEqual(recipe.source, GLAZY_API_URL)
        self.assertEqual(recipe.name, "Leach 4321 +1% Red Iron Oxide")
        self.assertEqual([line.original_name for line in recipe.addition_lines], ["Red Iron Oxide"])

    def test_glazy_api_url_fetches_directly_and_accepts_unwrapped_payload(self) -> None:
        for url in (GLAZY_API_URL, "http://api.glazy.org/api/recipes/3262/?view=recipe#materials"):
            with self.subTest(url=url):
                data = {**GLAZY_API_FIXTURE["data"], "name": "  "}
                with patch("importer._download_text", return_value=json.dumps(data)) as download:
                    recipe = Recipe.load(url)
                download.assert_called_once_with(url)
                self.assertEqual((recipe.name, recipe.provider, recipe.source), ("Glazy Recipe 3262", "glazy", url))
                self.assertEqual(len(recipe.base_lines), 4)
                self.assertEqual([line.original_name for line in recipe.addition_lines], ["Red Iron Oxide"])

    def test_glazy_api_accepts_alternate_ingredient_fields(self) -> None:
        for key in ("material_components", "recipeComponents", "components"):
            with self.subTest(key=key):
                payload = {key: [
                    {"materialName": " Silica ", "percentage_amount": 100, "is_additional": "0"},
                    {"name": "Red Iron Oxide", "amount": "1.25", "is_additional": "1"},
                ]}
                with patch("importer._download_text", return_value=json.dumps(payload)):
                    recipe = Recipe.load(GLAZY_API_URL)
                self.assertEqual(
                    [(line.original_name, line.amount, line.role) for line in recipe.lines],
                    [("Silica", 100.0, "base"), ("Red Iron Oxide", 1.25, "addition")],
                )

    def test_cli_inspect_and_batch_glazy_url(self) -> None:
        url = GLAZY_PAGE_URL
        with tempfile.TemporaryDirectory() as tmpdir:
            cli = ["--studio", tmpdir]
            with redirect_stdout(StringIO()):
                for material in ("Custer", "Flint", "Whiting", "EPK", "Iron Oxide, Red"):
                    self.assertEqual(main([*cli, "studio", "add", material]), 0)
                self.assertEqual(main([*cli, "studio", "alias", "Potash Feldspar (Zheng Yi SK7)", "Custer"]), 0)
                self.assertEqual(main([*cli, "studio", "alias", "Kaolin", "EPK"]), 0)
            with patch("importer._download_text", return_value=GLAZY_PAGE_FIXTURE) as download:
                inspect_out = StringIO()
                with redirect_stdout(inspect_out):
                    self.assertEqual(main([*cli, "inspect", url]), 0)
                download.assert_called_once_with(GLAZY_PAGE_URL)
                download.reset_mock()
                batch_out = StringIO()
                with redirect_stdout(batch_out):
                    self.assertEqual(main([*cli, "batch", url]), 0)
                download.assert_called_once_with(GLAZY_PAGE_URL)

        self.assertIn(f"Imported recipe from: {url}", inspect_out.getvalue())
        self.assertIn("Name: Leach 4321 +1% Red Iron Oxide", inspect_out.getvalue())
        self.assertIn("[addition] Red Iron Oxide: 1", inspect_out.getvalue())
        self.assertIn(f"Solved studio recipe from: {url}", batch_out.getvalue())
        self.assertIn("Name: Leach 4321 +1% Red Iron Oxide", batch_out.getvalue())
        self.assertRegex(batch_out.getvalue(), r"addition\s+Iron Oxide, Red\s+1\.00")

    def test_glazy_invalid_api_responses_raise_import_error(self) -> None:
        for response, error in (
            ("<html>Unavailable</html>", "Invalid Glazy JSON"),
            ("[]", "Invalid Glazy recipe response"),
            ('{"data":null}', "Invalid Glazy recipe response"),
            ('{"message":"Recipe not found"}', "Recipe not found"),
            ('{"error":{"message":"Recipe is private","status_code":404}}', "Recipe is private"),
            ('{"data":{"name":"Empty recipe"}}', "No recipe ingredients"),
            ('{"data":{"materialComponents":[]}}', "No recipe ingredients"),
            ('{"data":{"materialComponents":[null]}}', "Invalid Glazy ingredient 1"),
            ('{"data":{"materialComponents":[{"material":{},"percentageAmount":"10"}]}}', "Missing material name"),
        ):
            with self.subTest(response=response):
                with patch("importer._download_text", return_value=response):
                    with self.assertRaisesRegex(RecipeImportError, error):
                        Recipe.load(GLAZY_API_URL)

    def test_glazy_invalid_amounts_raise_import_error(self) -> None:
        for amount in (None, True, "not a number", "NaN", "1e9999", "0", -1):
            with self.subTest(amount=amount):
                response = json.dumps({"data": {"materialComponents": [
                    {"material": {"name": "Silica"}, "percentageAmount": amount},
                ]}})
                with patch("importer._download_text", return_value=response):
                    with self.assertRaisesRegex(RecipeImportError, "Invalid ingredient amount.*Silica"):
                        Recipe.load(GLAZY_API_URL)

    def test_glazy_fetch_failures_raise_import_error_and_cli_reports_them(self) -> None:
        for failure in (URLError("offline"), HTTPError(GLAZY_API_URL, 503, "Unavailable", None, None), IncompleteRead(b"")):
            with self.subTest(failure=failure), patch("importer.urllib.request.urlopen", side_effect=failure):
                with self.assertRaisesRegex(RecipeImportError, "Failed to fetch") as error:
                    Recipe.load(GLAZY_API_URL)
                self.assertIs(error.exception.__cause__, failure)
                with tempfile.TemporaryDirectory() as tmpdir, redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(main(["--studio", tmpdir, "inspect", GLAZY_API_URL]), 2)
                    self.assertIn(f"ERROR: Failed to fetch {GLAZY_API_URL}", stderr.getvalue())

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
