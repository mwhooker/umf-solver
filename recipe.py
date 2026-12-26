from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path

from errors import RecipeImportError
from utils import ensure_parent


@dataclass
class SourceRecipeLine:
    original_name: str
    amount: float
    role: str
    provider: str
    order: int


@dataclass
class Recipe:
    name: str | None
    provider: str
    source: str
    lines: list[SourceRecipeLine]

    @property
    def base_lines(self) -> list[SourceRecipeLine]:
        return [line for line in self.lines if line.role == "base"]

    @property
    def addition_lines(self) -> list[SourceRecipeLine]:
        return [line for line in self.lines if line.role == "addition"]

    def save(self, path: Path) -> None:
        try:
            ensure_parent(path)
            path.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise RecipeImportError(f"Cannot save source recipe to {path}: {exc}") from exc

    @classmethod
    def load(cls, source: Path | str) -> Recipe:
        from importer import _looks_like_url, _parse_recipe_text, _read_source_text, import_recipe

        label = str(source)
        if _looks_like_url(label):
            return import_recipe(label)
        path = Path(source)
        raw, label = _read_source_text(label)
        if path.suffix.lower() == ".json":
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise RecipeImportError(f"Cannot load source recipe from {path}: {exc}") from exc
            return cls._from_saved_data(data, path)
        if raw.lstrip().startswith("{"):
            try:
                data = json.loads(raw)
            except ValueError:
                pass
            else:
                if isinstance(data, dict) and {"provider", "lines"} <= data.keys():
                    return cls._from_saved_data(data, path)
        return _parse_recipe_text(raw, label)

    @classmethod
    def _from_saved_data(cls, data: dict, path: Path) -> Recipe:
        try:
            recipe = cls(
                name=data.get("name"),
                provider=data["provider"],
                source=data["source"],
                lines=[SourceRecipeLine(**line) for line in data.get("lines", [])],
            )
            if not isinstance(recipe.provider, str) or not isinstance(recipe.source, str):
                raise ValueError("provider and source must be strings")
            for line in recipe.lines:
                if (
                    line.role not in ("base", "addition")
                    or not isinstance(line.original_name, str)
                    or not math.isfinite(line.amount)
                ):
                    raise ValueError(f"invalid ingredient: {line}")
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise RecipeImportError(f"Cannot load source recipe from {path}: {exc}") from exc
        if not recipe.lines:
            raise RecipeImportError(f"Could not find recipe ingredients in {path}")
        return recipe
