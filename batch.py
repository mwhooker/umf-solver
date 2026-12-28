from __future__ import annotations

import math
import re
from bisect import bisect_right
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from constants import (
    COE_MODEL,
    COE_UNITS,
    DEFAULT_POWDER_DENSITY,
    ENGLISH_TURNER_COE_FACTORS,
    FLUXES_DEFAULT,
    GRAMS_PER_UNIT,
    R2O_OXIDES,
)
from db import OxideDB
from errors import ValidationError
from ontology import StudioRecipeLine
from state import StudioInventory
from utils import norm_key, normalize


WEIGHT_MODES = ("base", "total")
SEGER_RO = ["MgO", "CaO", "SrO", "BaO", "ZnO"]
SEGER_R2O3 = ["Al2O3", "B2O3", "Fe2O3"]
SEGER_RO2 = ["SiO2", "TiO2", "P2O5", "ZrO2", "SnO2"]
SEGER_OTHER = ["CoO", "CuO", "MnO", "NiO", "Cr2O3"]

_STULL_CRAZING_SILICA = (1.67, 2.1, 2.38, 2.7, 3.3, 3.9, 4.2, 5.4, 7.2)
_STULL_CRAZING_ALUMINA = (1.0, 0.50, 0.25, 0.23, 0.25, 0.28, 0.29, 0.49, 0.615)

UNIT_ALIASES = {
    "g": "g",
    "gram": "g",
    "grams": "g",
    "oz": "oz",
    "ounce": "oz",
    "ounces": "oz",
    "lb": "lb",
    "lbs": "lb",
    "pound": "lb",
    "pounds": "lb",
    "kg": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
}


@dataclass(frozen=True)
class OxideAnalysis:
    """Flux-normalized UMF, fired-oxide percentages, and grams per mole of UMF."""

    umf: dict[str, float]
    mole_percent: dict[str, float]
    weight_percent: dict[str, float]
    formula_weight: float


@dataclass(frozen=True)
class UMFMetrics:
    """Molar glaze ratios, estimated LOI and COE, and Stull chart placement."""

    sio2_al2o3: float
    r2o_ro: float
    loi: float
    coe: float
    coe_model: str = COE_MODEL
    coe_units: str = COE_UNITS
    stull_region: str = "undefined"
    stull_notes: str = ""


@dataclass
class UMFComparisonRow:
    oxide: str
    source_umf: float
    result_umf: float
    error: float
    limit: float


@dataclass
class UMFComparison:
    rows: list[UMFComparisonRow]
    source_metrics: UMFMetrics | None = None
    result_metrics: UMFMetrics | None = None
    source_label: str = "source"

    @property
    def outside_tolerance(self) -> list[str]:
        return [row.oxide for row in self.rows if row.error > row.limit + 1e-9]


@dataclass(frozen=True)
class Slurry:
    """Water batching for a dry batch, in the batch's weight unit (or recipe parts if unscaled)."""

    dry_weight: float
    water_weight: float
    stock_liquid_weight: float
    water_percent: float
    sg: float
    powder_density: float
    unit: str | None

    @property
    def water_to_add(self) -> float:
        return max(0.0, self.water_weight - self.stock_liquid_weight)

    @property
    def total_weight(self) -> float:
        return self.dry_weight + self.water_weight

    def milliliters(self, weight: float) -> float | None:
        return None if self.unit is None else weight * GRAMS_PER_UNIT[self.unit]

    @property
    def volume_ml(self) -> float | None:
        return self.milliliters(self.dry_weight / self.powder_density + self.water_weight)


@dataclass
class BatchCost:
    """Known ingredient costs and totals, with absolute costs omitted for recipe parts."""

    ingredient_costs: dict[str, float]
    total_cost: float | None
    cost_per_kg_dry: float | None
    unpriced_materials: list[str]


@dataclass
class Batch:
    name: str | None
    source: str
    provider: str
    lines: list[StudioRecipeLine]
    mode: str
    umf_comparison: UMFComparison | None = None
    weight_amount: float | None = None
    weight_unit: str | None = None
    anchor_name: str | None = None
    anchor_amount: float | None = None
    anchor_unit: str | None = None
    weight_mode: str = "base"
    water_percent: float | None = None
    sg: float | None = None
    powder_density: float = DEFAULT_POWDER_DENSITY

    def scaled_lines(self) -> list[tuple[StudioRecipeLine, float]]:
        return scale_recipe_lines(self, self.weight_amount, self.anchor_name, self.anchor_amount, self.weight_mode)

    def dry_weight(self) -> float:
        """Scaled dry weight of base and additions, excluding stock-solution liquid."""
        return sum(amount * _dry_fraction(line) for line, amount in self.scaled_lines())

    def cost(self, inventory: StudioInventory) -> BatchCost:
        """Price weighed stock, including solution liquid, against the whole dry batch."""
        lines = [(line, amount) for line, amount in self.scaled_lines() if amount > 0]
        dry_weight = sum(amount * _dry_fraction(line) for line, amount in lines)
        unit = self.weight_unit or self.anchor_unit
        kg_per_unit = GRAMS_PER_UNIT[normalize_unit(unit)] / GRAMS_PER_UNIT["kg"] if unit else None
        ingredient_costs: dict[str, float] = {}
        normalized_costs: list[float] = []
        unpriced: set[str] = set()
        for line, amount in lines:
            item = inventory.find_by_name(line.name)
            if item is None or item.price_per_kg is None:
                unpriced.add(line.name if item is None else item.name)
                continue
            if kg_per_unit is not None:
                cost = (amount * kg_per_unit) * item.price_per_kg
                ingredient_costs[item.name] = ingredient_costs.get(item.name, 0.0) + cost
            if dry_weight > 0:
                normalized_costs.append((amount / dry_weight) * item.price_per_kg)
        return BatchCost(
            ingredient_costs=ingredient_costs,
            total_cost=sum(ingredient_costs.values()) if ingredient_costs else None,
            cost_per_kg_dry=sum(normalized_costs) if normalized_costs else None,
            unpriced_materials=sorted(unpriced, key=str.casefold),
        )

    def slurry(self) -> Slurry | None:
        if self.water_percent is not None and self.sg is not None:
            raise ValidationError("Use either --water or --sg, not both.")
        density = self.powder_density
        if not math.isfinite(density) or density <= 1.0:
            raise ValidationError("Powder density must be finite and greater than 1.0 (the density of water).")
        if self.water_percent is None and self.sg is None:
            return None
        if self.water_percent is not None and (not math.isfinite(self.water_percent) or self.water_percent <= 0):
            raise ValidationError("Water percentage must be finite and greater than zero.")
        water_percent = (
            self.water_percent if self.sg is None else water_percent_for_sg(self.sg, density)
        )
        lines = self.scaled_lines()
        dry = sum(amount * _dry_fraction(line) for line, amount in lines)
        if dry <= 0:
            raise ValidationError("Cannot add water to an empty recipe.")
        water = dry * water_percent / 100.0
        stock_liquid = sum(amount for _line, amount in lines) - dry
        if stock_liquid > water + 1e-9 * dry:
            raise ValidationError(
                f"Stock solutions already supply more liquid ({stock_liquid / dry * 100:.6g}% of dry weight) "
                f"than the requested water ({water_percent:.6g}%)."
            )
        return Slurry(
            dry_weight=dry,
            water_weight=water,
            stock_liquid_weight=max(0.0, stock_liquid),
            water_percent=water_percent,
            sg=(dry + water) / (dry / density + water),
            powder_density=density,
            unit=self.weight_unit or self.anchor_unit,
        )

    def materials(self, role: str = "base") -> dict[str, float]:
        materials: dict[str, float] = {}
        for line in self.lines:
            if line.role != role:
                continue
            for material, fraction in line.contributions.items():
                materials[material] = materials.get(material, 0.0) + line.amount * fraction
        return materials

    def umf_metrics(self, db: OxideDB) -> UMFMetrics:
        return calculate_umf_metrics(db, self.materials())


def normalize_unit(unit: str) -> str:
    key = unit.strip().lower()
    if key not in UNIT_ALIASES:
        raise ValidationError(f"Unsupported batch unit: {unit}")
    return UNIT_ALIASES[key]


def parse_unit_price(raw: str) -> float:
    """Return a price per kg from an amount per unit of weight."""
    amount_text, sep, unit_text = raw.partition("/")
    if not sep:
        raise ValidationError(f"Invalid price '{raw}'. Use an amount per unit, e.g. 4.50/kg.")
    unit = UNIT_ALIASES.get(unit_text.strip().lower())
    if unit is None:
        raise ValidationError(f"Unsupported price unit: {unit_text}. Use kg, g, lb, or oz.")
    try:
        amount = float(amount_text.strip().removeprefix("$"))
    except ValueError as exc:
        raise ValidationError(f"Invalid price amount: {amount_text}.") from exc
    price_per_kg = amount * (GRAMS_PER_UNIT["kg"] / GRAMS_PER_UNIT[unit])
    if not math.isfinite(price_per_kg) or price_per_kg < 0:
        raise ValidationError("Price must be finite and non-negative when expressed per kg.")
    return price_per_kg


def parse_batch_quantity(raw: str | None) -> Tuple[float | None, str | None]:
    if raw is None:
        return None, None
    text = raw.strip()
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*([A-Za-z]+)", text)
    if match is None:
        raise ValidationError(f"Invalid batch quantity '{raw}'. Use forms like 100g, 100 oz, 2lb, or 1.5kg.")
    amount = float(match.group(1))
    if not math.isfinite(amount) or amount <= 0:
        raise ValidationError("Batch quantity must be greater than zero.")
    unit = normalize_unit(match.group(2))
    return amount, unit


def parse_scale_target(raw: str | None) -> Tuple[str | None, float | None, str | None]:
    if raw is None:
        return None, None, None
    if "=" not in raw:
        raise ValidationError(f"Invalid scale target '{raw}'. Use NAME=100g.")
    name, quantity = raw.rsplit("=", 1)
    target_name = normalize(name)
    if not target_name:
        raise ValidationError(f"Invalid scale target '{raw}'. Ingredient name cannot be empty.")
    amount, unit = parse_batch_quantity(quantity)
    return target_name, amount, unit


def water_percent_for_sg(sg: float, powder_density: float = DEFAULT_POWDER_DENSITY) -> float:
    """Water as a percentage of dry weight for a target slurry specific gravity (Brongniart's formula)."""
    # Brongniart: dry = (SG - 1) * density / (density - 1) * volume, with water = SG * volume - dry.
    if not math.isfinite(powder_density) or powder_density <= 1.0:
        raise ValidationError("Powder density must be finite and greater than 1.0 (the density of water).")
    if not math.isfinite(sg) or not 1.0 < sg < powder_density:
        raise ValidationError(
            f"Specific gravity must be greater than 1.0 and less than the powder density ({powder_density:.6g})."
        )
    return 100.0 * (powder_density - sg) / (powder_density * (sg - 1.0))


def parse_water_percent(raw: str | float | None) -> float | None:
    if raw is None:
        return None
    try:
        percent = float(raw.strip().removesuffix("%") if isinstance(raw, str) else raw)
    except ValueError as exc:
        raise ValidationError(f"Invalid water percentage '{raw}'. Use forms like 70 or 70%.") from exc
    if not math.isfinite(percent) or percent <= 0:
        raise ValidationError("Water percentage must be finite and greater than zero.")
    return percent


def _dry_fraction(line: StudioRecipeLine) -> float:
    return min(1.0, sum(line.contributions.values()))


def scale_recipe_lines(
    batch: Batch,
    batch_amount: float | None,
    scale_target_name: str | None = None,
    scale_target_amount: float | None = None,
    weight_mode: str = "base",
) -> List[Tuple[StudioRecipeLine, float]]:
    if batch_amount is not None and scale_target_name is not None:
        raise ValidationError("Use either --weight or --anchor, not both.")

    if scale_target_name is not None:
        target_key = norm_key(scale_target_name)
        target_matches = [line for line in batch.lines if norm_key(line.name) == target_key]
        if not target_matches:
            raise ValidationError(f"Scale target not found in studio recipe: {scale_target_name}")
        if len(target_matches) > 1:
            raise ValidationError(f"Scale target is ambiguous in studio recipe: {scale_target_name}")
        current_amount = target_matches[0].amount
        if current_amount <= 0.0:
            raise ValidationError(f"Scale target has non-positive amount: {scale_target_name}")
        if scale_target_amount is None or not math.isfinite(scale_target_amount) or scale_target_amount <= 0:
            raise ValidationError("Anchor quantity must be finite and greater than zero.")
        scale = scale_target_amount / current_amount
        return [(line, line.amount * scale) for line in batch.lines]

    if batch_amount is None:
        return [(line, line.amount) for line in batch.lines]

    if not math.isfinite(batch_amount) or batch_amount <= 0:
        raise ValidationError("Batch quantity must be finite and greater than zero.")
    if weight_mode not in WEIGHT_MODES:
        raise ValidationError(f"Unsupported weight mode: {weight_mode}. Use base or total.")
    dry_parts = sum(
        line.amount * _dry_fraction(line) for line in batch.lines if weight_mode == "total" or line.role == "base"
    )
    if dry_parts <= 0:
        raise ValidationError(f"Cannot scale a recipe with no {'' if weight_mode == 'total' else 'base '}ingredients.")
    scale = batch_amount / dry_parts
    return [(line, line.amount * scale) for line in batch.lines]


def oxide_order(db: OxideDB) -> list[str]:
    return FLUXES_DEFAULT + [oxide for oxide in db.oxides if oxide not in FLUXES_DEFAULT]


def calculate_oxide_analysis(db: OxideDB, materials: dict[str, float]) -> OxideAnalysis:
    """Calculate oxide analysis for canonical dry-base material amounts."""
    moles = db.oxide_moles_from_recipe(materials)
    if not moles:
        return OxideAnalysis({}, {}, {}, 0.0)
    umf, _ = db.umf_from_moles(moles, FLUXES_DEFAULT)
    ordered_umf = {oxide: umf[oxide] for oxide in oxide_order(db) if oxide in umf}
    weights = {oxide: moles[oxide] * db.mw[oxide] for oxide in ordered_umf}
    total_moles = sum(moles.values())
    total_weight = sum(weights.values())
    return OxideAnalysis(
        umf=ordered_umf,
        mole_percent={oxide: 100.0 * moles[oxide] / total_moles for oxide in ordered_umf},
        weight_percent={oxide: 100.0 * weight / total_weight for oxide, weight in weights.items()},
        formula_weight=sum(value * db.mw[oxide] for oxide, value in ordered_umf.items()),
    )


def umf_table_rows(db: OxideDB, recipe_db_names: Dict[str, float]) -> Tuple[List[Tuple[str, float, float]], float]:
    moles = db.oxide_moles_from_recipe(recipe_db_names)
    umf, flux_moles = db.umf_from_moles(moles, FLUXES_DEFAULT)
    rows: List[Tuple[str, float, float]] = []
    for oxide in oxide_order(db):
        if oxide in moles or oxide in umf:
            rows.append((oxide, float(moles.get(oxide, 0.0)), float(umf.get(oxide, 0.0))))
    return rows, flux_moles


def seger_group_sums(umf: Dict[str, float]) -> Dict[str, float]:
    return {
        "RO": sum(umf.get(oxide, 0.0) for oxide in SEGER_RO),
        "R2O": sum(umf.get(oxide, 0.0) for oxide in R2O_OXIDES),
        "R2O3": sum(umf.get(oxide, 0.0) for oxide in SEGER_R2O3),
        "RO2": sum(umf.get(oxide, 0.0) for oxide in SEGER_RO2),
        "Other": sum(umf.get(oxide, 0.0) for oxide in SEGER_OTHER),
    }


def safe_div(numerator: float, denominator: float) -> float:
    if abs(denominator) <= 1e-12:
        return float("nan")
    return numerator / denominator


def classify_stull(sio2_umf: float | None, al2o3_umf: float | None) -> tuple[str, str]:
    """Return the surface region and any notes from the Stull overlay."""
    if sio2_umf is None or al2o3_umf is None or not (
        math.isfinite(sio2_umf) and math.isfinite(al2o3_umf)
    ):
        return "undefined", ""
    if not (0.6 <= sio2_umf <= 7.2 and 0.08 <= al2o3_umf <= 1.0):
        return "undefined", "outside the Stull chart"

    # Redraw of Stull chart 1 (cone 11, 0.3 K2O : 0.7 CaO).
    unfused = 0.42 + (sio2_umf - 0.6) * (1.0 - 0.42) / (2.8 - 0.6)
    underfired = 0.08 + (sio2_umf - 2.4) * (0.65 - 0.08) / (7.2 - 2.4)
    matte = 0.08 + (sio2_umf - 0.6) * (1.0 - 0.08) / (4.0 - 0.6)
    satin = 0.242 + (sio2_umf - 1.2) * (1.0 - 0.242) / (5.0 - 1.2)

    notes = []
    if al2o3_umf >= unfused or math.isclose(al2o3_umf, unfused):
        region = "unmelted"
        notes.append("high-alumina unfused region or boundary")
    elif al2o3_umf <= underfired or math.isclose(al2o3_umf, underfired):
        region = "unmelted"
        notes.append("high-silica under-fired region or boundary")
    elif al2o3_umf >= matte:
        region = "matte"
    elif al2o3_umf >= satin:
        region = "satin"
    else:
        region = "glossy"

    upper = bisect_right(_STULL_CRAZING_SILICA, sio2_umf)
    if upper == 0:
        crazing = _STULL_CRAZING_ALUMINA[0]
    elif upper == len(_STULL_CRAZING_SILICA):
        crazing = _STULL_CRAZING_ALUMINA[-1]
    else:
        x0, x1 = _STULL_CRAZING_SILICA[upper - 1:upper + 1]
        y0, y1 = _STULL_CRAZING_ALUMINA[upper - 1:upper + 1]
        crazing = y0 + (y1 - y0) * (sio2_umf - x0) / (x1 - x0)
    if math.isclose(al2o3_umf, crazing):
        notes.append("on the Stull crazing boundary")
    elif al2o3_umf < crazing:
        notes.append("in the Stull crazing region")
    return region, "; ".join(notes)


def normalize_target_umf(
    db: OxideDB, target_umf: dict[str, float], fluxes: Sequence[str] = FLUXES_DEFAULT,
) -> dict[str, float]:
    """Validate oxide mole amounts and normalize them to a unit flux sum."""
    if not target_umf:
        raise ValidationError("Target UMF must include at least one oxide.")
    oxide_names = {oxide.casefold(): oxide for oxide in db.oxides}
    normalized = {}
    for name, value in target_umf.items():
        oxide = oxide_names.get(name.strip().casefold())
        if oxide is None:
            raise ValidationError(f"Unknown target oxide: {name}")
        if not math.isfinite(value) or value < 0:
            raise ValidationError(f"Target {oxide} must be finite and non-negative.")
        normalized[oxide] = value
    flux_sum = sum(normalized.get(oxide, 0.0) for oxide in fluxes)
    if not math.isfinite(flux_sum) or flux_sum <= 0:
        raise ValidationError("Target UMF must have a finite, positive flux sum.")
    result = {oxide: value / flux_sum for oxide, value in normalized.items()}
    if not all(math.isfinite(value) for value in result.values()):
        raise ValidationError("Normalized target oxide values must be finite.")
    return result


def calculate_umf_metrics(db: OxideDB, materials: dict[str, float]) -> UMFMetrics:
    """Calculate glaze metrics from canonical dry-base amounts."""
    return _umf_metrics(db, materials, db.oxide_moles_from_recipe(materials))


def _umf_metrics(db: OxideDB, materials: dict[str, float], moles: dict[str, float]) -> UMFMetrics:
    # Weight each material's estimated LOI by its share of the dry base.
    loi = safe_div(
        sum(amount * db.material_loi(mat) for mat, amount in materials.items() if amount),
        sum(materials.values()),
    )
    return _chemistry_metrics(db, moles, loi)


def calculate_umf_metrics_from_umf(db: OxideDB, umf: dict[str, float]) -> UMFMetrics:
    """Calculate target chemistry metrics; LOI is not known from oxide moles."""
    return _chemistry_metrics(db, umf, math.nan)


def _chemistry_metrics(db: OxideDB, moles: dict[str, float], loi: float) -> UMFMetrics:
    groups = seger_group_sums(moles)
    oxide_weights = {oxide: amount * db.mw[oxide] for oxide, amount in moles.items() if amount}
    # Normalize fired oxides to 100 wt%, then convert 10⁻⁸ to 10⁻⁷/°C.
    coe = safe_div(
        10 * sum(weight * ENGLISH_TURNER_COE_FACTORS.get(oxide, math.nan) for oxide, weight in oxide_weights.items()),
        sum(oxide_weights.values()),
    )
    flux_moles = db.flux_moles(moles, FLUXES_DEFAULT)
    sio2_moles = moles.get("SiO2", 0.0)
    al2o3_moles = moles.get("Al2O3", 0.0)
    stull_region, stull_notes = "undefined", ""
    if math.isfinite(flux_moles) and flux_moles > 0 and sio2_moles and al2o3_moles:
        stull_region, stull_notes = classify_stull(sio2_moles / flux_moles, al2o3_moles / flux_moles)
    return UMFMetrics(
        sio2_al2o3=safe_div(sio2_moles, al2o3_moles),
        r2o_ro=safe_div(groups["R2O"], groups["RO"]),
        loi=loi,
        coe=coe,
        stull_region=stull_region,
        stull_notes=stull_notes,
    )


def compare_base_umf(
    db: OxideDB, source: dict[str, float], result: dict[str, float], tolerance: float
) -> UMFComparison:
    if not source:
        return UMFComparison([], calculate_umf_metrics(db, source), calculate_umf_metrics(db, result))

    source_moles = db.oxide_moles_from_recipe(source)
    result_moles = db.oxide_moles_from_recipe(result)
    source_umf, _ = db.umf_from_moles(source_moles, FLUXES_DEFAULT)
    result_umf, _ = db.umf_from_moles(result_moles, FLUXES_DEFAULT)
    return UMFComparison(
        _umf_comparison_rows(source_umf, result_umf, tolerance),
        _umf_metrics(db, source, source_moles), _umf_metrics(db, result, result_moles),
    )


def compare_target_umf(
    db: OxideDB, target_umf: dict[str, float], result: dict[str, float], tolerance: float,
) -> UMFComparison:
    """Compare a normalized target to canonical dry-base material amounts."""
    result_moles = db.oxide_moles_from_recipe(result)
    result_umf, _ = db.umf_from_moles(result_moles, FLUXES_DEFAULT)
    return UMFComparison(
        _umf_comparison_rows(target_umf, result_umf, tolerance),
        calculate_umf_metrics_from_umf(db, target_umf), _umf_metrics(db, result, result_moles),
        source_label="target",
    )


def _umf_comparison_rows(
    source_umf: dict[str, float], result_umf: dict[str, float], tolerance: float,
) -> list[UMFComparisonRow]:
    source_umf = dict(source_umf)
    source_umf["R2O"] = sum(source_umf.get(oxide, 0.0) for oxide in R2O_OXIDES)
    result_umf["R2O"] = sum(result_umf.get(oxide, 0.0) for oxide in R2O_OXIDES)

    rows = []
    for oxide in sorted(source_umf.keys() | result_umf.keys()):
        source_value = source_umf.get(oxide, 0.0)
        result_value = result_umf.get(oxide, 0.0)
        error = abs(source_value - result_value)
        limit = tolerance * max(1.0, abs(source_value))
        rows.append(UMFComparisonRow(oxide, source_value, result_value, error, limit))
    return rows
