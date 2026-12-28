import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from cli import _read_custom_analysis
from constants import FLUXES_DEFAULT
from db import OxideDB
from recipe import SourceRecipeLine
from studio import DEFAULT_DB_PATH
from umf import Recipe, Studio, ValidationError, main


class CustomMaterialsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.studio = Studio.load(self.root / "studio")

    def test_persistence_is_studio_local_and_updates_current_resolver(self) -> None:
        self.assertEqual(self.studio.list_custom_materials(), [])
        self.assertIsNone(self.studio.get_custom_material("Local Wood Ash"))
        self.assertFalse(self.studio.remove_custom_material("Local Wood Ash"))
        self.assertFalse(self.studio.custom_materials_path.exists())
        item = self.studio.add_custom_material(
            " Local   Wood Ash ", {"cao": 42, "SiO2": 15, "K2O": 6.5}, loi=28, notes="Kiln 2, lot A",
        )
        self.assertEqual(item.name, "Local Wood Ash")
        self.assertEqual(item.oxides, {"CaO": 42.0, "SiO2": 15.0, "K2O": 6.5})
        self.assertEqual(self.studio.resolve("local wood ash").matched_material, item.name)
        self.assertEqual(self.studio.inventory.items, [])
        self.assertEqual(self.studio.custom_materials_path, self.root / "studio" / "custom_materials.json")
        self.assertEqual(json.loads(self.studio.custom_materials_path.read_text()), {
            "items": [{"name": item.name, "oxides": dict(item.oxides), "loi": 28.0, "notes": "Kiln 2, lot A"}],
        })
        reloaded = Studio.load(self.studio.state_dir)
        self.assertEqual(reloaded.get_custom_material("LOCAL  WOOD ASH"), item)
        self.assertEqual(reloaded.list_custom_materials(), [item])
        self.assertEqual(reloaded.db.material_loi(item.name), 28)
        self.assertFalse(Studio.load(self.root / "another-studio").db.has_material(item.name))

        self.assertTrue(reloaded.remove_custom_material("Local wood ash"))
        self.assertFalse(reloaded.db.has_material(item.name))
        self.assertEqual(reloaded.resolve(item.name).status, "unresolved")
        self.assertEqual(Studio.load(self.studio.state_dir).list_custom_materials(), [])

    def test_in_memory_changes_and_studio_save(self) -> None:
        item = self.studio.add_custom_material("Local Clay", {"SiO2": 58, "Al2O3": 30}, save=False)
        self.assertEqual(self.studio.db.material_loi(item.name), 12)
        self.assertFalse(Studio.load(self.studio.state_dir).db.has_material(item.name))
        self.studio.save()
        self.assertEqual(Studio.load(self.studio.state_dir).get_custom_material(item.name), item)
        self.studio.remove_custom_material(item.name, save=False)
        self.assertFalse(self.studio.db.has_material(item.name))
        self.assertTrue(Studio.load(self.studio.state_dir).db.has_material(item.name))
        self.studio.save()
        self.assertFalse(Studio.load(self.studio.state_dir).db.has_material(item.name))

    def test_override_replaces_whole_analysis_and_removal_restores_builtin(self) -> None:
        base = OxideDB.load(DEFAULT_DB_PATH)
        original = base.coeffs_moles_per_gram("Custer")
        item = self.studio.add_custom_material("custer", {"K2O": 20, "SiO2": 60}, loi=0)
        self.assertEqual(item.name, "Custer")
        self.assertEqual(self.studio.db.all_materials(), base.all_materials())
        self.assertIn("Al2O3", original)
        self.assertEqual(self.studio.db.coeffs_moles_per_gram("Custer"), {
            "SiO2": 0.6 / base.mw["SiO2"], "K2O": 0.2 / base.mw["K2O"],
        })
        self.assertEqual(self.studio.db.material_loi("Custer"), 0)
        self.assertEqual(Studio.load(self.studio.state_dir).db.material_loi("Custer"), 0)
        isolated = Studio.load(self.root / "other")
        self.assertEqual(isolated.db.coeffs_moles_per_gram("Custer"), original)
        self.assertEqual(isolated.db.material_loi("Custer"), base.material_loi("Custer"))

        self.studio.add_custom_material("Local Clay", {"SiO2": 50})
        self.studio.remove_custom_material("CUSTER")
        for studio in (self.studio, Studio.load(self.studio.state_dir)):
            self.assertEqual(studio.db.coeffs_moles_per_gram("Custer"), original)
            self.assertEqual(studio.db.material_loi("Custer"), base.material_loi("Custer"))
            self.assertEqual(studio.db.all_materials(), base.all_materials() + ["Local Clay"])

    def test_source_umf_and_metrics_use_new_and_overridden_analyses(self) -> None:
        self.studio.add_custom_material("Local Wood Ash", {"CaO": 42, "SiO2": 15}, loi=28)
        self.studio.add_custom_material("Custer", {"K2O": 20, "SiO2": 60, "Al2O3": 10})
        recipe = Recipe(None, "generic", "test.txt", [
            SourceRecipeLine("local wood ash", 25, "base", "generic", 0),
            SourceRecipeLine("Custer", 75, "base", "generic", 1),
        ])
        analysis, metrics = self.studio.source_analysis_summary(recipe)
        mw = self.studio.db.mw
        flux = 10.5 / mw["CaO"] + 15 / mw["K2O"]
        self.assertAlmostEqual(analysis.umf["CaO"], (10.5 / mw["CaO"]) / flux)
        self.assertAlmostEqual(analysis.umf["K2O"], (15 / mw["K2O"]) / flux)
        self.assertAlmostEqual(analysis.umf["SiO2"], (48.75 / mw["SiO2"]) / flux)
        self.assertAlmostEqual(metrics.sio2_al2o3, (48.75 / mw["SiO2"]) / (7.5 / mw["Al2O3"]))
        self.assertAlmostEqual(metrics.loi, 0.25 * 28 + 0.75 * 10)

    def test_target_solver_uses_custom_analyses_of_stocked_materials(self) -> None:
        for name in ("New Local Feldspar", "Custer"):
            with self.subTest(name=name):
                studio = Studio.load(self.root / name)
                studio.add_custom_material(name, {"CaO": 30, "Al2O3": 10, "SiO2": 50}, loi=5)
                studio.add_material(name)
                studio = Studio.load(studio.state_dir)
                mw = studio.db.mw
                target = {"CaO": 30 / mw["CaO"], "Al2O3": 10 / mw["Al2O3"], "SiO2": 50 / mw["SiO2"]}
                batch = studio.solve_target_umf(target, max_materials=1, tolerance=1e-6)
                self.assertEqual(list(batch.materials()), [name])
                self.assertAlmostEqual(batch.materials()[name], 100)
                self.assertEqual(batch.umf_comparison.outside_tolerance, [])
                self.assertAlmostEqual(batch.umf_metrics(studio.db).loi, 5)
                actual, _ = studio.db.umf_from_moles(studio.db.oxide_moles_from_recipe(batch.materials()), FLUXES_DEFAULT)
                self.assertAlmostEqual(actual["CaO"], 1)
                self.assertAlmostEqual(actual["SiO2"], target["SiO2"] / target["CaO"])

    def test_invalid_custom_analyses_do_not_modify_state(self) -> None:
        self.studio.add_custom_material("Local Clay", {"SiO2": 60}, save=False)
        cases = (
            (" ", {"SiO2": 60}, {}, "name cannot be empty"),
            ("local clay", {"SiO2": 60}, {}, "already exists"),
            ("Test", {}, {}, "at least one positive oxide"),
            ("Test", {"SiO2": 0}, {}, "at least one positive oxide"),
            ("Test", ["SiO2"], {}, "must map oxide names"),
            ("Test", {"FakeOxide": 4}, {}, "Unknown oxide"),
            ("Test", {"cao": 10, "CaO": 10}, {}, "Duplicate oxide"),
            ("Test", {"SiO2": 75, "CaO": 26}, {}, "cannot sum"),
            ("Test", {"SiO2": 75}, {"loi": 26}, "cannot sum"),
            ("Test", {"SiO2": 75}, {"notes": []}, "notes must be text"),
        )
        for name, oxides, options, message in cases:
            with self.subTest(name=name, oxides=oxides, options=options), self.assertRaisesRegex(ValidationError, message):
                self.studio.add_custom_material(name, oxides, **options)
        for bad in (-1, 101, float("nan"), float("inf"), True, "many"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValidationError, "SiO2 must be a finite percentage"):
                    self.studio.add_custom_material("Test", {"SiO2": bad})
                with self.assertRaisesRegex(ValidationError, "LOI must be a finite percentage"):
                    self.studio.add_custom_material("Test", {"SiO2": 75}, loi=bad)
        self.assertEqual([entry.name for entry in self.studio.list_custom_materials()], ["Local Clay"])
        self.assertFalse(self.studio.db.has_material("Test"))
        self.assertFalse(self.studio.custom_materials_path.exists())

    def test_invalid_saved_state_and_save_failure_raise_validation_error(self) -> None:
        self.studio.save()
        path = self.studio.custom_materials_path
        for content in ("{", "[]", '{"items":[null]}', '{"items":[{"name":"Bad","oxides":{"Other":2}}]}'):
            with self.subTest(content=content), self.assertRaisesRegex(ValidationError, "Cannot load studio state"):
                path.write_text(content, encoding="utf-8")
                Studio.load(self.studio.state_dir)
        path.unlink()
        path.mkdir()
        with self.assertRaisesRegex(ValidationError, "Cannot save studio state"):
            self.studio.add_custom_material("Local Clay", {"SiO2": 75})
        self.assertFalse(self.studio.db.has_material("Local Clay"))
        self.assertEqual(self.studio.list_custom_materials(), [])

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                code = main(["--studio", str(self.studio.state_dir), "studio", "material", *args])
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), errors.getvalue()

    def test_cli_add_list_show_and_remove(self) -> None:
        self.assertEqual(self.run_cli("list"), (0, "Custom materials:\n  (none)\n", ""))
        code, output, errors = self.run_cli(
            "add", "Local Wood Ash", "--oxide", "cao=42", "--oxide", "K2O=6.5", "--loi", "28", "--notes", "Lot A",
        )
        self.assertEqual((code, output, errors), (0, "Added custom material: Local Wood Ash\n", ""))
        self.assertEqual(self.run_cli("list"), (0, "Custom materials:\n  Local Wood Ash\n", ""))
        code, output, errors = self.run_cli("show", "local wood ash")
        self.assertEqual((code, errors), (0, ""))
        for line in ("Local Wood Ash", "Oxides (wt%)", "CaO: 42", "K2O: 6.5", "LOI: 28%", "Notes: Lot A"):
            self.assertIn(line, output)
        self.assertNotIn("estimated", output)
        self.assertEqual(self.run_cli("remove", "Local Wood Ash"), (0, "Removed custom material: Local Wood Ash\n", ""))
        self.assertEqual(self.run_cli("list"), (0, "Custom materials:\n  (none)\n", ""))
        self.assertEqual(self.run_cli("remove", "Custer"), (0, "(not a custom material) Custer\n", ""))

    def test_cli_imports_json_and_csv(self) -> None:
        json_file = self.root / "clay.json"
        json_file.write_text('{"oxides":{"SiO2":55,"Al2O3":30},"loi":12,"notes":"Upper seam"}', encoding="utf-8")
        csv_file = self.root / "ash.csv"
        csv_file.write_text("oxide,wt_percent\nCaO,42\nSiO2,15\nLOI,28\n", encoding="utf-8")
        bare_file = self.root / "bare.csv"
        bare_file.write_text("oxide,wt_percent\nSiO2,75\n", encoding="utf-8")
        for name, flag, file, options in (
            ("Local Clay", "--file", json_file, ()),
            ("Local Ash", "--from-file", csv_file, ("--notes", "Kiln 2", "--loi", "0")),
            ("Bare Analysis", "--file", bare_file, ()),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.run_cli("add", name, flag, str(file), *options)[0], 0)
        reloaded = Studio.load(self.studio.state_dir)
        clay = reloaded.get_custom_material("Local Clay")
        self.assertEqual((clay.oxides, clay.loi, clay.notes), ({"SiO2": 55, "Al2O3": 30}, 12, "Upper seam"))
        ash = reloaded.get_custom_material("Local Ash")
        self.assertEqual((ash.oxides, ash.loi, ash.notes), ({"CaO": 42, "SiO2": 15}, 0, "Kiln 2"))
        self.assertIn("LOI: 25% (estimated)", self.run_cli("show", "Bare Analysis")[1])

    def test_json_analysis_import_rejects_duplicate_keys(self) -> None:
        path = self.root / "duplicates.json"
        for content, duplicate in (
            ('{"oxides":{"SiO2":50,"SiO2":60}}', "SiO2"),
            ('{"oxides":{"SiO2":50,"sio2":60}}', "sio2"),
            ('{"oxides":{"SiO2":50},"loi":10,"loi":20}', "loi"),
        ):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(ValidationError, f"Duplicate JSON key: {duplicate}"):
                    _read_custom_analysis(path)

    def test_cli_errors_are_reported_without_saving(self) -> None:
        bad_json = self.root / "bad.json"
        bad_json.write_text("[]", encoding="utf-8")
        bad_csv = self.root / "bad.csv"
        bad_csv.write_text("oxide,wt_percent\nCaO\n", encoding="utf-8")
        for args, message in (
            (("show", "missing"), "Custom material not found"),
            (("add", "Test"), "one of the arguments"),
            (("add", "Test", "--oxide", "CaO=42", "--file", str(bad_csv)), "not allowed with argument"),
            (("add", "Test", "--oxide", "CaO"), "Use --oxide OXIDE=WT%"),
            (("add", "Test", "--oxide", "CaO=heavy"), "Invalid weight percentage"),
            (("add", "Test", "--oxide", "CaO=5", "--oxide", "cao=4"), "Duplicate oxide"),
            (("add", "Test", "--oxide", "Unlisted=5"), "Unknown oxide"),
            (("add", "Test", "--file", str(bad_json)), "Expected a JSON object"),
            (("add", "Test", "--file", str(bad_csv)), "CSV line 2"),
            (("add", "Test", "--file", str(self.root / "missing.json")), "Cannot read custom analysis"),
        ):
            with self.subTest(args=args):
                code, output, errors = self.run_cli(*args)
                self.assertEqual((code, output), (2, ""))
                self.assertIn(message, errors)
        self.assertFalse(self.studio.custom_materials_path.exists())
