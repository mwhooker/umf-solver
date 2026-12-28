import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from errors import DatabaseError


@dataclass
class OxideDB:
    mw: Dict[str, float]                 # oxide -> g/mol
    materials: pd.DataFrame              # index = material, oxide columns wt% per 100g
    oxides: List[str]                    # oxide names
    _explicit_loi: Dict[str, float] = field(default_factory=dict, repr=False)

    @staticmethod
    def load(db_path: Path) -> "OxideDB":
        try:
            df = pd.read_csv(db_path).rename(columns={"Unnamed: 0": "Material"})
        except (OSError, ValueError) as exc:
            raise DatabaseError(f"Cannot read oxide DB at {db_path}: {exc}") from exc
        if "Material" not in df.columns:
            raise DatabaseError("DB CSV missing 'Unnamed: 0' column (expected Matrix-style format).")
        if df.empty:
            raise DatabaseError("DB CSV is missing the molar-weight row.")

        oxide_cols = [c for c in df.columns if c not in ["Material", "Total"]]
        mw_row = df.iloc[0]
        mw: Dict[str, float] = {}
        for ox in oxide_cols:
            v = mw_row.get(ox)
            if pd.isna(v):
                continue
            try:
                mw[ox] = float(v)
            except ValueError as exc:
                raise DatabaseError(f"Invalid molar weight for {ox}: {v}") from exc
            if not math.isfinite(mw[ox]) or mw[ox] <= 0:
                raise DatabaseError(f"Invalid molar weight for {ox}: {v}")

        materials = df.iloc[1:].set_index("Material")
        for ox in oxide_cols:
            if ox in materials.columns:
                materials[ox] = pd.to_numeric(materials[ox], errors="coerce")

        return OxideDB(mw=mw, materials=materials, oxides=list(mw.keys()))

    def with_material_analyses(
        self, analyses: Mapping[str, Mapping[str, float]], loi: Mapping[str, float],
    ) -> "OxideDB":
        """Overlay validated analyses by canonical name, replacing whole rows."""
        if not analyses:
            return self
        materials = self.materials.astype({oxide: float for oxide in self.oxides})
        for name, oxides in analyses.items():
            row = dict(oxides)
            if "Total" in materials.columns:
                row["Total"] = math.fsum(oxides.values())
            materials.loc[name] = pd.Series(row, dtype=float)
        explicit_loi = {name: value for name, value in self._explicit_loi.items() if name not in analyses}
        explicit_loi.update(loi)
        return OxideDB(self.mw, materials, self.oxides, explicit_loi)

    def has_material(self, name: str) -> bool:
        return name in self.materials.index

    def all_materials(self) -> List[str]:
        return self.materials.index.tolist()

    def material_loi(self, material: str) -> float:
        """Use explicit LOI when supplied, otherwise estimate from the modeled oxides."""
        if not self.has_material(material):
            raise DatabaseError(f"Canonical material not found in DB: {material}")
        if material in self._explicit_loi:
            return self._explicit_loi[material]
        row = self.materials.loc[material]
        oxide_total = sum(float(row[ox]) for ox in self.oxides if ox in row and pd.notna(row[ox]))
        return max(0.0, 100.0 - oxide_total)

    def coeffs_moles_per_gram(self, material: str) -> Dict[str, float]:
        """a[o] = moles oxide o per gram material"""
        if not self.has_material(material):
            raise DatabaseError(f"Canonical material not found in DB: {material}")
        row = self.materials.loc[material]
        a: Dict[str, float] = {}
        for ox, mwv in self.mw.items():
            pct = row.get(ox)
            if pct is None or pd.isna(pct):
                continue
            a[ox] = (float(pct) / 100.0) / mwv
        return a

    def oxide_moles_from_recipe(self, recipe_db_names: Dict[str, float]) -> Dict[str, float]:
        moles: Dict[str, float] = {ox: 0.0 for ox in self.oxides}
        for mat, grams in recipe_db_names.items():
            if grams == 0:
                continue
            a = self.coeffs_moles_per_gram(mat)
            for ox, k in a.items():
                moles[ox] += grams * k
        return {ox: v for ox, v in moles.items() if abs(v) > 1e-12}

    @staticmethod
    def flux_moles(moles: Dict[str, float], fluxes: List[str]) -> float:
        return sum(moles.get(oxide, 0.0) for oxide in fluxes)

    def umf_from_moles(self, moles: Dict[str, float], fluxes: List[str]) -> Tuple[Dict[str, float], float]:
        F = self.flux_moles(moles, fluxes)
        if F <= 0:
            raise DatabaseError("Flux sum is zero; cannot compute UMF (no flux oxides present).")
        return {ox: moles.get(ox, 0.0) / F for ox in moles.keys()}, F
