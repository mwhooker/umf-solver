import csv
import math
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from constants import FLUXES_DEFAULT
from formatting import format_blend, format_blend_csv
from recipe import SourceRecipeLine
from umf import BlendPoint, Recipe, ResolutionError, Studio, ValidationError, biaxial_blend, calculate_umf_metrics, line_blend, main, triaxial_blend


def _recipe(*ingredients: tuple[str, float, str], provider: str = "generic") -> Recipe:
    return Recipe("Test glaze", provider, "test", [
        SourceRecipeLine(name, amount, role, provider, order)
        for order, (name, amount, role) in enumerate(ingredients)
    ])


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


class TestBlends(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.studio = Studio.load(self.directory)
        self.a = _recipe(
            ("Rutile", 2, "addition"), ("Custer", 20, "base"), ("Flint", 15, "base"),
            ("Whiting", 10, "base"), ("EPK", 5, "base"), ("Zero", 0, "base"),
        )
        self.b = _recipe(
            ("custer", 60, "base"), ("Flint", 50, "base"), ("Dolomite", 40, "base"),
            ("EPK", 50, "base"), ("rutile", 4, "addition"), ("Flint", 8, "addition"),
        )
        self.c = _recipe(("Custer", 40, "base"), ("Whiting", 60, "base"))

    def test_line_weights_and_recipe_amounts(self) -> None:
        with patch.object(Studio, "load", side_effect=AssertionError("Recipe-only blends don't need a studio")):
            points = line_blend(self.a, self.b, include_umf=False)
        self.assertIsInstance(points[0], BlendPoint)
        self.assertEqual([point.weights for point in points], [(1, 0), (.75, .25), (.5, .5), (.25, .75), (0, 1)])
        self.assertEqual([point.index for point in points], list(range(5)))
        first, _, middle, _, last = points
        self.assertEqual(first.recipe.addition_lines[0].amount, 4)
        self.assertEqual(last.recipe.addition_lines[0].amount, 2)
        self.assertEqual(last.recipe.base_lines[0].original_name, "custer")
        self.assertEqual(
            [(line.original_name, line.amount, line.role) for line in middle.recipe.lines],
            [
                ("Custer", 35, "base"), ("Flint", 27.5, "base"), ("Whiting", 10, "base"),
                ("EPK", 17.5, "base"), ("Dolomite", 10, "base"), ("Rutile", 3, "addition"),
                ("Flint", 2, "addition"),
            ],
        )
        self.assertEqual([line.order for line in middle.recipe.lines], list(range(7)))
        self.assertEqual(self.a.addition_lines[0].amount, 2)
        self.assertIsNone(middle.row)
        self.assertIsNone(middle.col)
        self.assertIsNone(middle.umf_rows)
        self.assertIsNone(middle.flux_moles)
        self.assertIsNone(middle.metrics)

    def test_triaxial_rows_corners_edges_and_interior(self) -> None:
        points = triaxial_blend(self.a, self.b, self.c, include_umf=False)
        self.assertEqual(len(points), 15)
        self.assertEqual([(p.row, p.col) for p in points], [(r, c) for r in range(5) for c in range(r + 1)])
        self.assertEqual([p.weights for p in (points[0], points[10], points[14])], [(1, 0, 0), (0, 1, 0), (0, 0, 1)])
        self.assertEqual(points[12].weights, (0, .5, .5))
        self.assertEqual(points[4].weights, (.5, .25, .25))
        self.assertEqual(points[4].recipe.addition_lines[0].amount, 2.5)
        for point in points:
            self.assertAlmostEqual(sum(point.weights), 1)
            self.assertTrue(all(weight >= 0 for weight in point.weights))
            self.assertAlmostEqual(sum(line.amount for line in point.recipe.base_lines), 100)
        self.assertEqual(
            [p.weights for p in triaxial_blend(self.a, self.b, self.c, steps=2, include_umf=False)],
            [(1, 0, 0), (0, 1, 0), (0, 0, 1)],
        )

    def test_oxide_moles_conserve_and_umf_is_recalculated(self) -> None:
        corners = [
            {"Custer": 40, "Flint": 30, "Whiting": 20, "EPK": 10},
            {"Custer": 30, "Flint": 25, "Dolomite": 20, "EPK": 25},
            {"Custer": 40, "Whiting": 60},
        ]
        db = self.studio.db
        corner_moles = [db.oxide_moles_from_recipe(base) for base in corners]
        for points in (
            line_blend(self.a, self.b, studio=self.studio),
            triaxial_blend(self.a, self.b, self.c, studio=self.studio),
        ):
            for point in points:
                with self.subTest(weights=point.weights):
                    oxides = {oxide for moles in corner_moles for oxide in moles}
                    expected_moles = {
                        oxide: sum(w * moles.get(oxide, 0) for w, moles in zip(point.weights, corner_moles))
                        for oxide in oxides
                    }
                    flux = sum(expected_moles.get(oxide, 0) for oxide in FLUXES_DEFAULT)
                    actual = {oxide: (moles, umf) for oxide, moles, umf in point.umf_rows}
                    self.assertEqual(set(actual), {oxide for oxide, moles in expected_moles.items() if moles})
                    self.assertAlmostEqual(point.flux_moles, flux)
                    self.assertAlmostEqual(sum(actual.get(oxide, (0, 0))[1] for oxide in FLUXES_DEFAULT), 1)
                    for oxide, (moles, umf) in actual.items():
                        self.assertAlmostEqual(moles, expected_moles[oxide])
                        self.assertAlmostEqual(umf, expected_moles[oxide] / flux)
                    materials = {material for base in corners for material in base}
                    expected_metrics = calculate_umf_metrics(db, {
                        material: sum(w * base.get(material, 0) for w, base in zip(point.weights, corners))
                        for material in materials
                    })
                    for metric in ("sio2_al2o3", "r2o_ro", "loi", "coe"):
                        self.assertAlmostEqual(getattr(point.metrics, metric), getattr(expected_metrics, metric))

    def test_additions_only_and_empty_corners(self) -> None:
        additions = _recipe(("Rutile", 4, "addition"))
        points = line_blend(additions, _recipe(), steps=3, studio=self.studio)
        self.assertEqual([point.recipe.lines[0].amount for point in points[:2]], [4, 2])
        self.assertEqual(points[-1].recipe.lines, [])
        for point in points:
            self.assertIsNone(point.umf_rows)
            self.assertIsNone(point.flux_moles)
            self.assertTrue(math.isnan(point.metrics.loi))

    def test_flux_free_corner_retains_metrics_and_does_not_abort_blend(self) -> None:
        self.studio.db.materials.loc["Flint", FLUXES_DEFAULT] = 0
        flint = _recipe(("Flint", 100, "base"))
        points = triaxial_blend(flint, self.a, self.b, steps=3, studio=self.studio)
        self.assertEqual(len(points), 6)
        corner = points[0]
        self.assertIsNone(corner.umf_rows)
        self.assertEqual(corner.flux_moles, 0)
        expected = calculate_umf_metrics(self.studio.db, {"Flint": 100})
        for metric in ("sio2_al2o3", "loi", "coe"):
            self.assertAlmostEqual(getattr(corner.metrics, metric), getattr(expected, metric))
        self.assertTrue(math.isnan(corner.metrics.r2o_ro))
        self.assertTrue(all(point.umf_rows for point in points[1:]))
        output = format_blend([corner])
        self.assertIn("Base UMF unavailable (no flux oxides).", output)
        self.assertRegex(output, r"LOI \(%\)\s+" + f"{expected.loi:.6f}")

    def test_resolves_ingredients_using_their_corner_provider(self) -> None:
        self.studio.catalog.provider_synonyms["digitalfire"]["test spar"] = "Silica"
        a = _recipe(("Test Spar", 50, "base"), ("Whiting", 50, "base"), provider="digitalfire")
        point = line_blend(a, self.c, steps=3, studio=self.studio)[1]
        source = self.studio.inspect(point.recipe, include_umf=True)
        self.assertEqual(source.resolutions[0][1].matched_material, "Flint")
        self.assertEqual(source.source_umf_rows, point.umf_rows)

    def test_unresolved_base_raises_only_when_computing_umf(self) -> None:
        unknown = _recipe(("Unknown Material", 50, "base"))
        self.assertEqual(line_blend(unknown, self.b, include_umf=False)[0].recipe.base_lines[0].amount, 100)
        with self.assertRaisesRegex(ResolutionError, "Unknown Material"):
            line_blend(unknown, self.b, studio=self.studio)

    def test_shared_names_across_providers_keep_separate_chemistry(self) -> None:
        self.studio.catalog.provider_synonyms["digitalfire"]["test material"] = "Silica"
        self.studio.catalog.provider_synonyms["generic"]["test material"] = "Whiting"
        a = _recipe(("Test Material", 50, "base"), ("Custer", 50, "base"), provider="digitalfire")
        b = _recipe(("test material", 50, "base"), ("Custer", 50, "base"), provider="generic")
        forward = line_blend(a, b, steps=3, studio=self.studio)[1]
        reversed_ = line_blend(b, a, steps=3, studio=self.studio)[1]
        for point in (forward, reversed_):
            self.assertCountEqual(
                [(line.original_name, line.provider, line.amount)
                 for line in point.recipe.base_lines if line.original_name.lower() == "test material"],
                [("Test Material", "digitalfire", 25), ("test material", "generic", 25)],
            )
        self.assertEqual(len(forward.umf_rows), len(reversed_.umf_rows))
        for (oxide, moles, umf), (other_oxide, other_moles, other_umf) in zip(forward.umf_rows, reversed_.umf_rows):
            self.assertEqual(oxide, other_oxide)
            self.assertAlmostEqual(moles, other_moles, places=12)
            self.assertAlmostEqual(umf, other_umf, places=12)
        self.assertAlmostEqual(forward.flux_moles, reversed_.flux_moles, places=12)
        expected = calculate_umf_metrics(self.studio.db, {
            "Custer": 50, "Flint": 25, "Whiting": 25,
        })
        for metric in ("sio2_al2o3", "r2o_ro", "loi", "coe"):
            self.assertAlmostEqual(getattr(forward.metrics, metric), getattr(expected, metric), places=12)
            self.assertAlmostEqual(getattr(reversed_.metrics, metric), getattr(expected, metric), places=12)

    def test_invalid_steps(self) -> None:
        for steps in (1, 0, -1, True, 2.0, "5"):
            with self.subTest(steps=steps):
                for function, args in ((line_blend, ("missing",) * 2), (triaxial_blend, ("missing",) * 3)):
                    with self.assertRaisesRegex(ValidationError, "at least 2"):
                        function(*args, steps=steps)

    def test_cli_line_and_triaxial(self) -> None:
        paths = [self.directory / f"{i}.json" for i in range(3)]
        for recipe, path in zip((self.a, self.b, self.c), paths):
            recipe.save(path)
        args = ["--studio", str(self.directory), "blend"]
        for mode, count, paths_used, weights in (
            ("line", 3, paths[:2], "A=50%, B=50%"),
            ("triaxial", 6, paths, "row 2, column 2; A=50%, B=0%, C=50%"),
        ):
            output = StringIO()
            with self.subTest(mode=mode), redirect_stdout(output):
                self.assertEqual(main([*args, mode, *map(str, paths_used), "--steps", "3", "--umf"]), 0)
                self.assertEqual(output.getvalue().count("Base UMF (additions excluded):"), count)
                self.assertIn(weights, output.getvalue())
                self.assertRegex(output.getvalue(), r"addition\s+Rutile\s+")
                for metric in ("SiO2:Al2O3", "R2O:RO", "LOI (%)", "COE"):
                    self.assertIn(metric, output.getvalue())
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*args, "line", *map(str, paths[:2])]), 0)
        self.assertEqual(output.getvalue().count("Line blend point"), 5)
        self.assertNotIn("Base UMF", output.getvalue())
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(main([*args, "line", *map(str, paths[:2]), "--steps", "1"]), 2)
        self.assertIn("at least 2", errors.getvalue())

    def test_biaxial_weights_corners_and_interior(self) -> None:
        d = _recipe(("Flint", 100, "base"), ("Rutile", 8, "addition"))
        corners = (self.a, self.b, self.c, d)
        with patch.object(Studio, "load", side_effect=AssertionError("Recipe-only blends don't need a studio")):
            points = biaxial_blend(*corners, include_umf=False)
        self.assertEqual(len(points), 25)
        self.assertEqual([(p.row, p.col) for p in points], [(r, c) for r in range(5) for c in range(5)])
        self.assertEqual([p.index for p in points], list(range(25)))
        for point in points:
            u, v = point.col / 4, point.row / 4
            self.assertEqual(point.weights, ((1 - u) * (1 - v), u * (1 - v), (1 - u) * v, u * v))
            self.assertAlmostEqual(sum(point.weights), 1)
            self.assertAlmostEqual(sum(line.amount for line in point.recipe.base_lines), 100)
        for corner, index in enumerate((0, 4, 20, 24)):
            self.assertEqual(points[index].weights, tuple(float(i == corner) for i in range(4)))
            pure = line_blend(corners[corner], self.a, steps=2, include_umf=False)[0]
            self.assertEqual(points[index].recipe.lines, pure.recipe.lines)
        self.assertEqual(points[12].weights, (.25, .25, .25, .25))
        self.assertEqual(
            {(line.role, line.original_name.lower()): line.amount for line in points[12].recipe.lines},
            {
                ("base", "custer"): 27.5, ("base", "flint"): 38.75, ("base", "whiting"): 20,
                ("base", "dolomite"): 5, ("base", "epk"): 8.75,
                ("addition", "rutile"): 3.5, ("addition", "flint"): 1,
            },
        )

    def test_biaxial_rectangular_grid_conserves_oxides_and_umf(self) -> None:
        bases = [
            {"Custer": 40, "Flint": 30, "Whiting": 20, "EPK": 10},
            {"Custer": 30, "Flint": 25, "Dolomite": 20, "EPK": 25},
            {"Custer": 40, "Whiting": 60},
            {"Flint": 50, "Whiting": 50},
        ]
        d = _recipe(("Flint", 50, "base"), ("Whiting", 50, "base"))
        db = self.studio.db
        corner_moles = [db.oxide_moles_from_recipe(base) for base in bases]
        points = biaxial_blend(self.a, self.b, self.c, d, rows=2, cols=4, studio=self.studio)
        self.assertEqual([(p.row, p.col) for p in points], [(r, c) for r in range(2) for c in range(4)])
        for point in points:
            with self.subTest(weights=point.weights):
                expected = {
                    oxide: sum(w * moles.get(oxide, 0) for w, moles in zip(point.weights, corner_moles))
                    for oxide in {oxide for moles in corner_moles for oxide in moles}
                }
                flux = sum(expected.get(oxide, 0) for oxide in FLUXES_DEFAULT)
                actual = {oxide: (moles, umf) for oxide, moles, umf in point.umf_rows}
                self.assertEqual(set(actual), {oxide for oxide, moles in expected.items() if moles})
                self.assertAlmostEqual(point.flux_moles, flux)
                self.assertAlmostEqual(sum(actual.get(oxide, (0, 0))[1] for oxide in FLUXES_DEFAULT), 1)
                for oxide, (moles, umf) in actual.items():
                    self.assertAlmostEqual(moles, expected[oxide])
                    self.assertAlmostEqual(umf, expected[oxide] / flux)
                materials = {material: sum(w * base.get(material, 0) for w, base in zip(point.weights, bases))
                             for base in bases for material in base}
                metrics = calculate_umf_metrics(db, materials)
                for metric in ("sio2_al2o3", "r2o_ro", "loi", "coe"):
                    self.assertAlmostEqual(getattr(point.metrics, metric), getattr(metrics, metric))

    def test_biaxial_invalid_rows_and_cols(self) -> None:
        for value in (1, 0, -1, True, 2.0, "5"):
            for name in ("rows", "cols"):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValidationError, f"Blend {name} must be an integer of at least 2"):
                        biaxial_blend(*["missing"] * 4, **{name: value})

    def test_blend_csv_round_trip(self) -> None:
        points = biaxial_blend(self.a, self.b, self.c, self.c, rows=3, cols=2, studio=self.studio)
        path = self.directory / "tiles.csv"
        path.write_text(format_blend_csv(points), encoding="utf-8", newline="")
        rows = _read_csv(path)
        self.assertEqual(
            list(rows[0])[:13],
            ["tile", "row", "column", "A %", "B %", "C %", "D %", "base: Custer", "base: Flint", "base: Whiting",
             "base: EPK", "base: Dolomite", "addition: Rutile"],
        )
        self.assertEqual(len(rows), 6)
        for row, point in zip(rows, points):
            self.assertEqual(
                (int(row["tile"]), int(row["row"]), int(row["column"])),
                (point.index + 1, point.row + 1, point.col + 1),
            )
            self.assertEqual([float(row[f"{c} %"]) for c in "ABCD"], [w * 100 for w in point.weights])
            amounts = {f"{line.role}: {line.original_name.lower()}": line.amount for line in point.recipe.lines}
            for header, value in row.items():
                if header.startswith(("base: ", "addition: ")):
                    self.assertAlmostEqual(float(value), amounts.get(header.lower(), 0))
            for oxide, _, umf in point.umf_rows:
                self.assertAlmostEqual(float(row[f"UMF {oxide}"]), umf)
            self.assertAlmostEqual(float(row["SiO2:Al2O3"]), point.metrics.sio2_al2o3)
            self.assertAlmostEqual(float(row["LOI (%)"]), point.metrics.loi)
            self.assertEqual(row["Stull region"].split(" (")[0], point.metrics.stull_region)

    def test_blend_csv_without_chemistry_blank_values_and_provider_headers(self) -> None:
        a = _recipe(("Spar, coarse", 100, "base"), provider="digitalfire")
        b = _recipe(("spar, coarse", 100, "base"), provider="generic")
        rows = list(csv.reader(StringIO(format_blend_csv(line_blend(a, b, steps=3, include_umf=False)))))
        self.assertEqual(rows, [
            ["tile", "row", "column", "A %", "B %",
             "base: Spar, coarse [digitalfire]", "base: spar, coarse [generic]"],
            ["1", "", "", "100", "0", "100", "0"],
            ["2", "", "", "50", "50", "50", "50"],
            ["3", "", "", "0", "100", "0", "100"],
        ])
        points = line_blend(_recipe(("Rutile", 4, "addition")), self.c, steps=2, studio=self.studio)
        first, second = csv.DictReader(StringIO(format_blend_csv(points)))
        self.assertEqual((first["UMF CaO"], first["SiO2:Al2O3"], first["LOI (%)"]), ("", "", ""))
        self.assertNotEqual(second["UMF CaO"], "")

    def test_cli_biaxial_and_csv_export(self) -> None:
        paths = [self.directory / f"{i}.json" for i in range(4)]
        for recipe, path in zip((self.a, self.b, self.c, self.c), paths):
            recipe.save(path)
        args = ["--studio", str(self.directory), "blend"]
        for mode, corners, options, count in (
            ("line", 2, [], 5), ("triaxial", 3, ["--steps", "3"], 6),
            ("biaxial", 4, [], 25), ("biaxial", 4, ["--rows", "2", "--cols", "3"], 6),
        ):
            target = self.directory / "sheets" / f"{mode}-{count}.csv"
            output = StringIO()
            with self.subTest(mode=mode, count=count), redirect_stdout(output):
                command = [*args, mode, *map(str, paths[:corners]), *options]
                self.assertEqual(main([*command, "--umf", "--csv", str(target)]), 0)
                self.assertEqual(output.getvalue().count("Base UMF (additions excluded):"), count)
                self.assertIn(f"Saved CSV: {target}", output.getvalue())
                rows = _read_csv(target)
                self.assertEqual(len(rows), count)
                self.assertIn("UMF SiO2", rows[0])
        self.assertIn("row 2, column 3; A=0%, B=0%, C=0%, D=100%", output.getvalue())

        plain = self.directory / "plain.csv"
        with redirect_stdout(StringIO()):
            self.assertEqual(main([*args, "biaxial", *map(str, paths), "--csv", str(plain)]), 0)
        self.assertNotIn("UMF SiO2", _read_csv(plain)[0])
        for options, message in (
            (["--rows", "1"], "rows must be"), (["--cols", "1"], "cols must be"),
            (["--csv", str(self.directory)], "Cannot write CSV"),
        ):
            with self.subTest(options=options), redirect_stderr(StringIO()) as errors:
                self.assertEqual(main([*args, "biaxial", *map(str, paths), *options]), 2)
                self.assertIn(message, errors.getvalue())

    def test_cli_batch_csv_export(self) -> None:
        for name in ("Custer", "Flint", "Whiting", "EPK"):
            self.studio.add_material(name)
        source = self.directory / "c.json"
        _recipe(("Custer", 40, "base"), ("Flint", 30, "base"), ("Whiting", 20, "base"),
                ("EPK", 10, "base"), ("EPK", 2, "addition")).save(source)
        target = self.directory / "batch.csv"
        args = ["--studio", str(self.directory), "batch", str(source), "--strict", "--weight", "1000g"]
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main([*args, "--water", "70", "--csv", str(target)]), 0)
        self.assertIn(f"Saved CSV: {target}", output.getvalue())
        rows = _read_csv(target)
        self.assertEqual(list(rows[0]), ["role", "name", "amount", "unit", "contributions", "reason"])
        self.assertEqual(
            [(row["role"], row["name"], float(row["amount"]), row["unit"]) for row in rows],
            [("base", "Custer", 400, "g"), ("base", "EPK", 100, "g"), ("base", "Flint", 300, "g"),
             ("base", "Whiting", 200, "g"), ("addition", "EPK", 20, "g"), ("water", "Water to add", 714, "g")],
        )
        with redirect_stdout(StringIO()):
            self.assertEqual(main([*args, "--csv", str(target)]), 0)
        self.assertEqual(len(_read_csv(target)), 5)

        with redirect_stdout(StringIO()):
            self.assertEqual(main([
                "--studio", str(self.directory), "target", "--from", str(source), "--csv", str(target),
            ]), 0)
        self.assertTrue(_read_csv(target))

    def test_cli_csv_refuses_to_overwrite_input_recipes(self) -> None:
        for name in ("Custer", "Flint", "Whiting", "EPK"):
            self.studio.add_material(name)
        paths = [self.directory / f"{i}.json" for i in range(4)]
        for path in paths:
            _recipe(("Custer", 40, "base"), ("Flint", 30, "base"), ("Whiting", 30, "base")).save(path)
        link = self.directory / "link.csv"
        link.symlink_to(paths[0])
        (self.directory / "sub").mkdir()
        cases = [
            (["blend", "line", *paths[:2]], paths[:2]),
            (["blend", "triaxial", *paths[:3]], paths[:3]),
            (["blend", "biaxial", *paths], paths),
            (["batch", paths[0], "--strict"], paths[:1]),
            (["target", "--from", paths[0]], paths[:1]),
        ]
        originals = [path.read_bytes() for path in paths]
        for command, sources in cases:
            for target in (*sources, link, self.directory / "sub" / ".." / "0.json"):
                with self.subTest(command=command[:2], target=target), redirect_stderr(StringIO()) as errors:
                    with redirect_stdout(StringIO()):
                        args = ["--studio", self.directory, *command, "--csv", target]
                        self.assertEqual(main(list(map(str, args))), 2)
                    self.assertIn("Refusing to overwrite input recipe", errors.getvalue())
                    self.assertEqual([path.read_bytes() for path in paths], originals)

    def test_cli_failed_csv_export_keeps_previous_file(self) -> None:
        paths = [self.directory / f"{i}.json" for i in range(2)]
        for recipe, path in zip((self.a, self.b), paths):
            recipe.save(path)
        sheets = self.directory / "sheets"
        sheets.mkdir()
        target = sheets / "tiles.csv"
        target.write_bytes(b"previous sheet")
        target.chmod(0o640)
        args = ["--studio", str(self.directory), "blend", "line", *map(str, paths), "--csv", str(target)]

        def partial_write(path: Path, text: str, **_kwargs: object) -> None:
            path.write_bytes(text[:10].encode())
            raise OSError("disk full")

        for failure in (
            patch.object(Path, "write_text", autospec=True, side_effect=partial_write),
            patch("cli.os.replace", side_effect=OSError("replace failed")),
        ):
            with failure, redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                self.assertEqual(main(args), 2)
            self.assertIn("Cannot write CSV", errors.getvalue())
            self.assertEqual(target.read_bytes(), b"previous sheet")
            self.assertEqual(list(sheets.iterdir()), [target])
        with redirect_stdout(StringIO()):
            self.assertEqual(main(args), 0)
        self.assertEqual(len(_read_csv(target)), 5)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(sheets.iterdir()), [target])
