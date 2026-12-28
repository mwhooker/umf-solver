from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from errors import RecipeImportError, ResolutionError, ValidationError
from recipe import Recipe
from utils import ensure_parent, normalize

if TYPE_CHECKING:
    from studio import Studio


_RECIPE_FILENAME = re.compile(r"[0-9a-f]{64}\.json")


def _key(value: str) -> str:
    return normalize(value).casefold()


def _cone_key(value: str) -> str:
    return _key(value).removeprefix("cone ").replace("–", "-").replace("—", "-").replace(" ", "")


def _in_range(value: float, minimum: float | None, maximum: float | None) -> bool:
    if minimum is None and maximum is None:
        return True
    return (
        math.isfinite(value)
        and (minimum is None or value >= minimum)
        and (maximum is None or value <= maximum)
    )


class RecipeLibrary:
    def __init__(self, state_dir: Path | str, *, studio: Studio | None = None) -> None:
        self.directory = Path(state_dir) / "recipes"
        self._studio = studio

    def _path(self, name: str) -> Path:
        if not isinstance(name, str) or not (key := _key(name)):
            raise ValidationError("Library recipe name cannot be empty.")
        slug = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{slug}.json"

    def save(self, recipe: Recipe, *, name: str | None = None) -> Recipe:
        if name is None:
            name = recipe.name or Path(recipe.source).stem
        path = self._path(name)
        if not recipe.lines:
            raise ValidationError("Cannot save a library recipe with no ingredients.")
        if path.is_symlink():
            raise ValidationError(f"Cannot save library recipe to a symbolic link: {path}")
        saved = replace(recipe, name=normalize(name))
        temporary_path = None
        try:
            ensure_parent(path)
            with NamedTemporaryFile(dir=path.parent, delete=False) as temporary_file:
                temporary_path = Path(temporary_file.name)
            saved.save(temporary_path)
            os.replace(temporary_path, path)
        except (OSError, RecipeImportError) as exc:
            raise RecipeImportError(f"Cannot save library recipe {name} to {path}: {exc}") from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return saved

    def list(self) -> list[Recipe]:
        recipes = []
        try:
            for path in sorted(self.directory.iterdir()):
                if not _RECIPE_FILENAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                    continue
                recipe = Recipe.load(path)
                if isinstance(recipe.name, str) and _key(recipe.name) and self._path(recipe.name) == path:
                    recipes.append(recipe)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ValidationError(f"Cannot list library recipes in {self.directory}: {exc}") from exc
        return sorted(recipes, key=lambda recipe: _key(recipe.name or ""))

    def get(self, name: str) -> Recipe:
        path = self._path(name)
        if path.is_symlink() or not path.is_file():
            raise ValidationError(f"Recipe not in library: {name}")
        return Recipe.load(path)

    def remove(self, name: str) -> bool:
        path = self._path(name)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ValidationError(f"Cannot remove library recipe {name}: {exc}") from exc
        return True

    def search(
        self, *, cone: str | None = None, atmosphere: str | None = None, tag: str | list[str] | None = None,
        material: str | None = None, stull: str | None = None,
        min_coe: float | None = None, max_coe: float | None = None,
        min_ratio: float | None = None, max_ratio: float | None = None,
    ) -> list[Recipe]:
        for label, minimum, maximum in (("COE", min_coe, max_coe), ("ratio", min_ratio, max_ratio)):
            if any(bound is not None and not math.isfinite(bound) for bound in (minimum, maximum)):
                raise ValidationError(f"{label} bounds must be finite.")
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValidationError(f"Minimum {label} cannot exceed maximum {label}.")

        tags = {_key(value) for value in ([tag] if isinstance(tag, str) else tag or [])}
        recipes = []
        studio = self._studio
        for recipe in self.list():
            if cone is not None and (recipe.cone is None or _cone_key(cone) != _cone_key(recipe.cone)):
                continue
            if atmosphere is not None and _key(atmosphere) not in {
                _key(value) for value in (recipe.atmosphere or "").split(",") if value.strip()
            }:
                continue
            if tags and not tags <= {_key(value) for value in recipe.tags}:
                continue
            if material is not None and not any(_key(line.original_name) == _key(material) for line in recipe.lines):
                continue
            if any(value is not None for value in (stull, min_coe, max_coe, min_ratio, max_ratio)):
                if studio is None:
                    from studio import Studio

                    studio = Studio.load(self.directory.parent)
                try:
                    _, _, metrics = studio.source_umf_summary(recipe, allow_flux_free=True)
                except ResolutionError:
                    continue
                if stull is not None and _key(stull) != _key(metrics.stull_region):
                    continue
                if not _in_range(metrics.coe, min_coe, max_coe) or not _in_range(metrics.sio2_al2o3, min_ratio, max_ratio):
                    continue
            recipes.append(recipe)
        return recipes
