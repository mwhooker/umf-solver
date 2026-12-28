from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Dict, List, Optional

from db import OxideDB
from errors import ValidationError
from ontology import MaterialMapping, StudioMaterial
from utils import ensure_parent, norm_key, normalize


@dataclass(frozen=True)
class CustomMaterial:
    name: str
    oxides: Mapping[str, float]
    loi: float | None = None
    notes: str = ""


def _analysis_percent(value: float, label: str) -> float:
    if isinstance(value, bool):
        raise ValidationError(f"{label} must be a finite percentage between 0 and 100.")
    try:
        percent = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError(f"{label} must be a finite percentage between 0 and 100.") from exc
    if not math.isfinite(percent) or not 0.0 <= percent <= 100.0:
        raise ValidationError(f"{label} must be a finite percentage between 0 and 100.")
    return percent


@dataclass
class CustomMaterials:
    items: List[CustomMaterial] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path, db: OxideDB) -> CustomMaterials:
        custom = cls()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ValidationError("Expected a custom material file with an items list.")
            for item in data["items"]:
                custom.add(db, **item)
        return custom

    def save(self, path: Path) -> None:
        ensure_parent(path)
        data = {
            "items": [
                {"name": item.name, "oxides": dict(item.oxides), "loi": item.loi, "notes": item.notes}
                for item in self.items
            ]
        }
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def get(self, name: str) -> CustomMaterial | None:
        target = norm_key(name)
        return next((item for item in self.items if norm_key(item.name) == target), None)

    def add(
        self, db: OxideDB, name: str, oxides: Mapping[str, float], loi: float | None = None, notes: str = "",
    ) -> CustomMaterial:
        if not isinstance(name, str) or not norm_key(name):
            raise ValidationError("Custom material name cannot be empty.")
        name = normalize(name)
        if self.get(name) is not None:
            raise ValidationError(f"Custom material already exists: {name}")
        if not db.has_material(name):
            key = norm_key(name)
            name = next((material for material in db.all_materials() if norm_key(material) == key), name)
        if not isinstance(notes, str):
            raise ValidationError("Custom material notes must be text.")
        if not isinstance(oxides, Mapping):
            raise ValidationError("Custom material oxides must map oxide names to weight percentages.")
        oxide_names = {oxide.casefold(): oxide for oxide in db.oxides}
        analysis: dict[str, float] = {}
        for name_or_alias, value in oxides.items():
            oxide = oxide_names.get(name_or_alias.strip().casefold()) if isinstance(name_or_alias, str) else None
            if oxide is None:
                raise ValidationError(f"Unknown oxide: {name_or_alias}")
            if oxide in analysis:
                raise ValidationError(f"Duplicate oxide: {oxide}")
            analysis[oxide] = _analysis_percent(value, oxide)
        total = math.fsum(analysis.values())
        if total <= 0.0:
            raise ValidationError("Custom material must contain at least one positive oxide weight percentage.")
        if loi is not None:
            loi = _analysis_percent(loi, "LOI")
        if total + (loi or 0.0) > 100.0 + 1e-9:
            raise ValidationError("Custom material oxide weight percentages and LOI cannot sum to more than 100.")
        item = CustomMaterial(name, MappingProxyType(analysis), loi, notes)
        self.items.append(item)
        return item


@dataclass
class StudioInventory:
    items: List[StudioMaterial] = field(default_factory=list)

    @staticmethod
    def load(path: Path) -> "StudioInventory":
        if not path.exists():
            return StudioInventory()
        data = json.loads(path.read_text(encoding="utf-8"))
        return StudioInventory(items=[StudioMaterial(**item) for item in data.get("items", [])])

    def save(self, path: Path) -> None:
        ensure_parent(path)
        items = []
        for item in self.items:
            entry = vars(item).copy()
            if item.price_per_kg is None:
                del entry["price_per_kg"]
            items.append(entry)
        data = {"items": items}
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def add(
        self,
        studio_name: str,
        material: str | None = None,
        contributions: Dict[str, float] | None = None,
        notes: str = "",
    ) -> StudioMaterial:
        studio_name = normalize(studio_name)
        for item in self.items:
            if norm_key(item.name) == norm_key(studio_name):
                raise ValueError(f"Studio material already exists: {studio_name}")
        if material is not None:
            if contributions is not None:
                raise ValueError("Provide either material or contributions, not both.")
            contributions = {normalize(material): 1.0}
        if not contributions:
            raise ValueError("Studio material must define at least one material contribution.")
        normalized_contributions = {
            normalize(name): float(fraction)
            for name, fraction in contributions.items()
            if float(fraction) > 0.0
        }
        if not normalized_contributions:
            raise ValueError("Studio material must define at least one positive material contribution.")
        item = StudioMaterial(name=studio_name, contributions=normalized_contributions, notes=notes)
        self.items.append(item)
        return item

    def remove(self, studio_name: str) -> bool:
        target = norm_key(studio_name)
        before = len(self.items)
        self.items = [item for item in self.items if norm_key(item.name) != target]
        return len(self.items) != before

    def find_by_name(self, name: str) -> Optional[StudioMaterial]:
        target = norm_key(name)
        for item in self.items:
            if norm_key(item.name) == target:
                return item
        return None

    def find_by_material(self, material: str) -> List[StudioMaterial]:
        material = normalize(material)
        return [item for item in self.items if item.supplies_material(material)]


@dataclass
class MaterialMappings:
    items: List[MaterialMapping] = field(default_factory=list)

    @staticmethod
    def load(path: Path) -> "MaterialMappings":
        if not path.exists():
            return MaterialMappings()
        data = json.loads(path.read_text(encoding="utf-8"))
        return MaterialMappings(items=[MaterialMapping(**item) for item in data.get("items", [])])

    def save(self, path: Path) -> None:
        ensure_parent(path)
        data = {"items": [item.__dict__ for item in self.items]}
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def get(self, source_term: str) -> Optional[MaterialMapping]:
        target = norm_key(source_term)
        for item in self.items:
            if norm_key(item.source_term) == target:
                return item
        return None

    def set(self, source_term: str, material: str) -> None:
        source_term = normalize(source_term)
        material = normalize(material)
        existing = self.get(source_term)
        if existing is not None:
            existing.material = material
            return
        self.items.append(MaterialMapping(source_term=source_term, material=material))

    def remove(self, source_term: str) -> bool:
        target = norm_key(source_term)
        before = len(self.items)
        self.items = [
            item for item in self.items
            if norm_key(item.source_term) != target
        ]
        return len(self.items) != before
