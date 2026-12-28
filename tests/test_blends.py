import math
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from constants import FLUXES_DEFAULT
from formatting import format_blend
from recipe import SourceRecipeLine
from umf import BlendPoint, Recipe, ResolutionError, Studio, ValidationError, calculate_umf_metrics, line_blend, main, triaxial_blend


def _recipe(*ingredients: tuple[str, float, str], provider: str = "generic") -> Recipe:
    return Recipe("Test glaze", provider, "test", [
        SourceRecipeLine(name, amount, role, provider, order)
        for order, (name, amount, role) in enumerate(ingredients)
    ])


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
