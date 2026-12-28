from __future__ import annotations

from typing import Dict, List, Sequence, Set

try:
    from ortools.linear_solver import pywraplp
except Exception:
    pywraplp = None

from constants import INTERNAL_SLACK_WEIGHTS, R2O_OXIDES
from db import OxideDB
from errors import SolverError


def solve_base_reformulation(
    db: OxideDB,
    target_base_materials: Dict[str, float],
    fixed_base_materials: Dict[str, float],
    available_materials: Sequence[str],
    max_materials: int,
    targets: List[str],
    fluxes: List[str],
    baseline_base_materials: Dict[str, float] | None = None,
    required_materials: Sequence[str] | None = None,
) -> Dict[str, float]:
    if pywraplp is None:
        raise SolverError("ortools is required. Install with: python3 -m pip install ortools")

    if not target_base_materials:
        return dict(fixed_base_materials)

    orig_moles = db.oxide_moles_from_recipe(target_base_materials)
    orig_umf, _ = db.umf_from_moles(orig_moles, fluxes)

    variable_mass_target = sum(target_base_materials.values()) - sum(fixed_base_materials.values())
    if variable_mass_target < -1e-9:
        raise SolverError("Fixed base materials exceed target base recipe mass.")
    if variable_mass_target <= 1e-9:
        return dict(fixed_base_materials)

    return _solve_umf(
        db, orig_umf, fixed_base_materials, available_materials, max_materials, targets, fluxes,
        variable_mass_target, baseline_base_materials if baseline_base_materials is not None else target_base_materials,
        required_materials,
    )


def solve_target_umf(
    db: OxideDB,
    target_umf: Dict[str, float],
    available_materials: Sequence[str],
    max_materials: int,
    targets: List[str],
    fluxes: List[str],
    variable_mass_target: float = 100.0,
    baseline_base_materials: Dict[str, float] | None = None,
) -> Dict[str, float]:
    if pywraplp is None:
        raise SolverError("ortools is required. Install with: python3 -m pip install ortools")
    return _solve_umf(
        db, target_umf, {}, available_materials, max_materials, targets, fluxes,
        variable_mass_target, baseline_base_materials, error_margin=1e-9,
    )


def _solve_umf(
    db: OxideDB,
    target_umf: Dict[str, float],
    fixed_base_materials: Dict[str, float],
    available_materials: Sequence[str],
    max_materials: int,
    targets: List[str],
    fluxes: List[str],
    variable_mass_target: float,
    baseline_base_materials: Dict[str, float] | None,
    required_materials: Sequence[str] | None = None,
    error_margin: float = 1e-7,
) -> Dict[str, float]:
    fixed_moles = db.oxide_moles_from_recipe(fixed_base_materials)
    allowed_db: Set[str] = {material for material in available_materials if db.has_material(material)}
    allowed_db = {material for material in allowed_db if material not in fixed_base_materials}
    if not allowed_db:
        raise SolverError("No available studio materials remain for reformulation.")

    mats = sorted(allowed_db)

    required = {material for material in (required_materials or []) if material in mats}
    baseline_source = baseline_base_materials or {}
    baseline_db = {m: baseline_source.get(m, 0.0) for m in mats}
    core_set = {m for m, v in baseline_db.items() if abs(v) > 1e-9}
    coeffs = {m: db.coeffs_moles_per_gram(m) for m in mats}
    fixed_flux = sum(fixed_moles.get(oxide, 0.0) for oxide in fluxes)
    # Spread the fixed flux over the variable mass to bound every z, including flux-free materials.
    flux_per_gram = {
        m: fixed_flux / variable_mass_target + sum(coeffs[m].get(oxide, 0.0) for oxide in fluxes)
        for m in mats
    }
    min_flux_per_gram = min(flux_per_gram.values())
    min_flux = max(1e-9, variable_mass_target * min_flux_per_gram)
    max_flux = variable_mass_target * max(flux_per_gram.values())
    if max_flux < min_flux:
        raise SolverError("No available studio base can supply enough flux to compute UMF.")

    def build_model(normalized: bool):
        solver = pywraplp.Solver.CreateSolver("CBC")
        if solver is None:
            raise SolverError("Failed to create CBC solver (ortools install issue).")
        # Charnes–Cooper: z = x / F, t = 1 / F. The residuals in this model are UMF errors.
        t = solver.NumVar(1 / max_flux, 1 / min_flux, "t") if normalized else 1.0
        weights = {m: solver.NumVar(0.0, solver.infinity(), f"weight[{m}]") for m in mats}
        used = {m: solver.IntVar(0, 1, f"used[{m}]") for m in mats}
        for m in mats:
            bound = variable_mass_target
            if normalized:
                bound = variable_mass_target / min_flux
                if flux_per_gram[m] > 0 and min_flux_per_gram >= 0:
                    bound = min(bound, 1 / flux_per_gram[m])
            solver.Add(weights[m] <= bound * used[m])
            if normalized:
                solver.Add(weights[m] <= variable_mass_target * t)
                solver.Add(weights[m] >= 1e-9 * (t - (1 - used[m]) / min_flux))
            else:
                solver.Add(weights[m] >= 1e-9 * used[m])
        solver.Add(sum(used.values()) <= int(max_materials))
        solver.Add(sum(weights.values()) == variable_mass_target * t)
        for m in required:
            solver.Add(used[m] == 1)

        def n_ox(oxide: str):
            return fixed_moles.get(oxide, 0.0) * t + sum(coeffs[m].get(oxide, 0.0) * weights[m] for m in mats)

        flux = sum(n_ox(oxide) for oxide in fluxes)
        if normalized:
            solver.Add(flux == 1.0)
        else:
            solver.Add(flux >= min_flux)

        slacks = []
        for target in targets:
            oxides = R2O_OXIDES if target == "R2O" else (target,)
            value = sum(target_umf.get(oxide, 0.0) for oxide in oxides)
            residual = sum(n_ox(oxide) for oxide in oxides) - value * (1.0 if normalized else flux)
            slack = solver.NumVar(0.0, solver.infinity(), f"slack[{target}]")
            solver.Add(slack >= residual)
            solver.Add(slack >= -residual)
            slacks.append(INTERNAL_SLACK_WEIGHTS.get(target, 1.0) * slack)

        return solver, weights, sum(slacks), sum(used[m] for m in mats if m not in core_set), flux, t

    solver, z, error, new_mats, _, t = build_model(normalized=True)
    solver.Minimize(error)
    if solver.Solve() != pywraplp.Solver.OPTIMAL:
        raise SolverError("MILP infeasible or solver error in stage-1 (slack minimization).")

    error_limit = solver.Objective().Value() + error_margin
    solver.Add(error <= error_limit)
    solver.Minimize(new_mats)
    if solver.Solve() != pywraplp.Solver.OPTIMAL:
        raise SolverError("Solver error in stage-2 (min new materials).")

    if baseline_base_materials is None:
        inverse_flux = t.solution_value()
        return {m: amount for m in mats if (amount := z[m].solution_value() / inverse_flux) > 1e-6}

    new_limit = round(solver.Objective().Value())
    # With the UMF error budget fixed, clear the denominator and minimize deviation in grams.
    solver, x, scaled_error, new_mats, flux, _ = build_model(normalized=False)
    solver.Add(scaled_error <= error_limit * flux)
    solver.Add(new_mats <= new_limit)
    deviations = []
    for m in mats:
        deviation = solver.NumVar(0.0, solver.infinity(), f"deviation[{m}]")
        solver.Add(deviation >= x[m] - baseline_db[m])
        solver.Add(deviation >= baseline_db[m] - x[m])
        deviations.append(deviation)
    solver.Minimize(sum(deviations))
    if solver.Solve() != pywraplp.Solver.OPTIMAL:
        raise SolverError("Solver error in stage-3 (min deviation).")

    solved = dict(fixed_base_materials)
    for material in mats:
        value = x[material].solution_value()
        if value > 1e-6:
            solved[material] = solved.get(material, 0.0) + value
    return solved
