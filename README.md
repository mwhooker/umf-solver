# umf-solver

Import glaze recipes, inspect their source chemistry, and turn them into weighable batches using your studio's materials.

```bash
uv sync
uv run umf studio check
```

## Studio: stock your shelf

Studio inventory and aliases are stored in `studio_inventory.json` and `material_mappings.json` under the state directory. Use `umf --studio DIR …` to select it per command, or set `UMF_STATE_DIR`. If neither is set, the default is `.umf_state` next to the installed module.

```bash
export UMF_STATE_DIR="$HOME/.umf_state"
uv run umf studio add Custer
uv run umf studio add "Silica 325M" --material Flint --notes "fine mesh"
uv run umf studio add "Soda Ash Solution 18%" --contains "Soda Ash=0.18"
uv run umf studio add "Clay Blend" --contains "EPK=0.6" "OM4=0.4"
uv run umf studio price Custer 4.50/kg
uv run umf studio price "Silica 325M" 2.00/lb
uv run umf studio alias "Potash Feldspar" Custer
uv run umf studio alias
uv run umf studio list
uv run umf studio remove "Clay Blend"
uv run umf studio alias --remove "Potash Feldspar"
```

Use a canonical DB name to add it directly, or give your stock its own label. A solution or blend lists its active material fractions; any remainder (such as water) contributes weight but not modeled oxides. Generic concepts such as `Potash Feldspar` stay ambiguous until you confirm a material with an alias.

Prices are optional and apply to the named studio stock, not the canonical material. Enter an amount per kg, g, lb, or oz (an initial `$` is optional); `studio list` displays the saved price per kg. Use the same currency for all prices.

### Custom material analyses

Use a local analysis for a clay or ash that is not in the bundled database, or use the name of a built-in material to override its analysis for this studio only. Analyses are saved in `<state_dir>/custom_materials.json` and used automatically for UMF, glaze metrics, and solving. Adding an analysis does not stock the material; use `studio add` to make it available for batching.

```bash
uv run umf studio material add "Local Wood Ash" --oxide CaO=42.0 --oxide SiO2=15.0 --oxide K2O=6.5 --loi 28.0
uv run umf studio material list
uv run umf studio material show "Local Wood Ash"
uv run umf studio add "Local Wood Ash"
uv run umf studio remove "Local Wood Ash"
uv run umf studio material remove "Local Wood Ash"
```

Use `--notes` to record details such as the supplier or lot. To import, use `uv run umf studio material add "Local Clay" --file analysis.json` (or `analysis.csv`). JSON contains an `oxides` object and optional `loi` and `notes` fields, for example:

```json
{"oxides": {"SiO2": 55, "Al2O3": 30}, "loi": 12, "notes": "Sample from upper seam"}
```

CSV uses one oxide per row with an optional `LOI` row:

```csv
oxide,wt_percent
SiO2,55
Al2O3,30
LOI,12
```

`--loi` and `--notes` can override file values. Enter oxide names from the database (case-insensitive) and non-negative weight percentages; at least one oxide must be positive, and the oxides plus any explicit LOI cannot exceed 100%. Values are not renormalized. Omitted oxides contribute zero, including when overriding a built-in analysis. If no LOI is set, it is estimated from the missing weight. To replace a saved analysis, remove it and add the new one. Removing an override restores the built-in analysis; before removing a new custom material, remove or update inventory entries and aliases that reference it.

## Inspect: understand a source recipe

```bash
uv run umf inspect https://digitalfire.com/recipe/g1214m
uv run umf inspect https://glazy.org/recipes/3262
uv run umf inspect glaze.txt --umf --save recipes/glaze.source.json
uv run umf inspect glaze.txt --analysis
```

Inspect reports original names, amounts, base versus additions, and how studio terms resolve. `--umf` computes source base chemistry, excluding additions. `--save` preserves the original formula and metadata as JSON without changing studio state. Supported sources include Digitalfire recipe URLs, Glazy recipe URLs, saved source JSON, plain text, and legacy `material,parts` CSV.

Use `--analysis` to show UMF, Mole %, and Weight % side-by-side and report formula weight (g/mol of the flux-normalized formula). Mole and weight percentages each total 100% of the modeled fired oxides, excluding any loss on ignition.

`umf inspect`, `umf batch`, and `Recipe.load()` read public Glazy recipe pages (`https://glazy.org/recipes/<id>`) directly, without a manual export. Imports retain the recipe name, original URL, base versus addition roles, and any available firing metadata: cone or range, atmosphere, surface, transparency, tags, and notes. Legacy Glazy API URLs (`https://api.glazy.org/api/recipes/<id>`) are also accepted; if the API returns 404, the importer tries the corresponding public page. Saved recipe JSON without metadata still loads.

## Library: keep studio recipes locally

```bash
uv run umf library save glaze.txt --name "Clear Base" --cone 6 --atmosphere oxidation \
  --surface glossy --transparency transparent --tag clear --tag tested --notes "Tested on stoneware"
uv run umf library list
uv run umf library show "Clear Base" --umf
uv run umf library search --cone 6 --atmosphere oxidation --tag clear --material Silica
uv run umf library search --stull glossy --min-coe 50 --max-coe 80 --min-ratio 6 --max-ratio 12
uv run umf library remove "Clear Base"
```

The library stores source recipes as JSON under `<state_dir>/recipes/`. It uses the same studio selection as the other commands (`umf --studio DIR library …` or `UMF_STATE_DIR`). `save` accepts the same recipe URLs and files as `inspect`. It uses the imported recipe name unless overridden. Saving under the same name replaces that entry; name lookup is case-insensitive. Metadata options override individual fields, and repeatable `--tag` adds tags to any imported tags.

Search combines filters with AND, including repeated tags. Text matching is case-insensitive. Cone ranges match the stored range, e.g. `--cone 5-6`, and material filters match an original ingredient name in the base or additions. Chemistry filters use the source dry base and studio aliases, not studio stock. Numeric bounds are inclusive: COE is in 10⁻⁷/°C and ratio means molar SiO2:Al2O3. Chemistry searches omit recipes with unresolved base ingredients and recipes whose requested numeric metric is undefined.

## Batch: make a weighable recipe

```bash
uv run umf batch recipes/glaze.source.json --weight 1000g --umf
uv run umf batch https://glazy.org/recipes/3262 --weight 1000g
uv run umf batch glaze.txt --weight 1000g --weight-mode total --water 70%
uv run umf batch glaze.txt --weight 1000g --sg 1.48 --powder-density 2.6
uv run umf batch glaze.txt --strict --anchor "Soda Ash Solution 18%=100g"
uv run umf batch glaze.txt --swap "Kona F-4 Feldspar=Minspar" --max-materials 6 --tolerance 0.25
```

By default, batch uses stocked materials to rebalance the entire base and compares source and result UMF. It refuses results outside tolerance for any oxide or the R2O group. The default allows absolute error of 0.25 UMF units when the source value is at most 1, and 25% of the source value otherwise. `--strict` uses 1:1 material matching instead of rebalancing; `--swap` explicitly replaces a base material. Additions remain separate and are not substituted.

`--weight` sets a dry batch weight. With the default `--weight-mode base`, the base is scaled to that weight and additions are extra; `--weight-mode total` scales base plus additions together to it. `--anchor` instead fixes one studio stock line by name to a given weight. Quantities accept g, kg, oz, and lb. With neither option, amounts are shown in parts. `--umf` adds detailed result chemistry and flux ratios and, in strict mode, shows the comparison when available.

### Batch cost

`batch` and `target` show costs automatically when any ingredient has a price. Use `--cost` to show missing prices even when none are set. With `--weight` or `--anchor`, the output includes per-ingredient costs and the batch total; without a weight, it shows only cost per kg dry. A stock solution is priced by its full weighed amount, including liquid. The per-kg figure divides by the total dry weight, including additions but excluding liquid; separately added water is not priced. Missing prices are listed as a warning, and any amounts shown account only for priced ingredients.

### Water and specific gravity

Every batch reports its **dry total** (base plus additions). Add `--water PERCENT` (water as a percentage of dry weight, `70` or `70%`) or `--sg SG` (target slurry specific gravity), not both, to also get the water weight and mL, wet slurry total, estimated volume, and effective water % and SG.

`--sg` uses Brongniart's formula, `dry = (SG - 1) * D / (D - 1) * volume`, where `D` is the dry powder density (`--powder-density`, default 2.6 g/cm³). Solving for water gives `water / dry = (D - SG) / (D * (SG - 1))`, so SG must be greater than 1.0 and less than `D`. Volume is `dry / D + water`, with water at 1 g/mL. It is an estimate: check the real bucket with a hydrometer or by weighing a known volume, and hold some water back.

Any part of a stock material not listed in its contributions is treated as water: it is left out of the dry weight and counts toward the requested water, and the output shows how much is left to add. A request for less water than the stock solutions already contain is rejected. Without `--weight` or `--anchor`, weights are in parts and mL and volume are omitted.

## Target: synthesize from a target UMF

```bash
uv run umf target --oxide SiO2=3.5 --oxide Al2O3=0.4 --oxide CaO=0.7 --oxide K2O=0.3 \
  --weight 500g --water 70%
uv run umf target --from glaze.txt --oxide B2O3=0.1 --al2o3 0.4 --sio2-al2o3 8 --umf
```

Stock the materials you want to use before solving. Oxide names are case-insensitive. All oxide amounts are divided by their total flux moles if the flux sum is not 1. With `--from`, the starting chemistry is the recipe's dry base UMF; additions are not carried into the synthesized batch. Explicit oxide values override that chemistry before normalization. `--sio2` and `--al2o3` override those oxides, and `--sio2-al2o3` adjusts silica to the requested molar ratio unless you supplied `--sio2`, in which case it adjusts alumina. Don't combine the ratio with both shortcuts.

The command prints the batch and compares the normalized target and result, including glaze metrics. Target LOI is undefined because oxide moles alone don't give the raw materials' firing loss. `--umf` adds the full result UMF table. Use `--max-materials` to limit the number of ingredients (default 6). The solver rejects batches outside `--tolerance` (default 0.25 times the larger of 1 or the target UMF for each oxide or R2O), including excess oxides omitted from the target. Scaling and slurry options work the same as for `batch`.

## Blend: test between source recipes

```bash
uv run umf blend line glaze-a.txt glaze-b.txt --steps 5 --umf
uv run umf blend triaxial glaze-a.txt glaze-b.txt glaze-c.txt --steps 5 --umf
uv run umf blend biaxial a.txt b.txt c.txt d.txt --rows 5 --cols 5 --umf --csv tiles.csv
```

The input recipes accept the same files and URLs as `inspect`. A five-step line blend prints five recipes, with A/B percentages of 100/0, 75/25, 50/50, 25/75, and 0/100. A five-step triaxial blend prints 15 recipes in five triangular rows, starting with pure A and ending with the B–C edge. Both commands default to five steps and require at least two.

A biaxial blend is a grid between four corners: A top-left, B top-right, C bottom-left and D bottom-right. Each tile's corner weights are bilinear in its row and column, so the four corner tiles are the pure recipes and the weights always total 100%. Tiles print row by row, left to right. `--rows` and `--cols` default to 5 and must each be at least 2.

Each corner's positive dry base total is scaled to 100 parts, and its additions are scaled by the same factor. A corner without a positive base total is left unscaled. The calculators mix those normalized amounts by corner weight, keeping the base and additions separate. Use `--umf` to show the UMF and glaze metrics for each blended base; additions do not contribute to the chemistry. The oxide moles mix proportionally, but UMF values are recalculated using each point's total flux moles, not averaged from the corners.

### CSV export

```bash
uv run umf blend line glaze-a.txt glaze-b.txt --csv line.csv
uv run umf batch glaze.txt --weight 1000g --water 70% --csv batch.csv
```

`--csv PATH` writes a file in addition to the printed output, creating parent directories and replacing any existing file. It refuses to overwrite one of the command's input recipes, and a failed export leaves an existing file untouched.

Every blend command exports a test tile sheet with one row per tile: tile number, grid row and column (blank for line blends), corner percentages, and parts of each ingredient, with base and addition columns kept separate. With `--umf`, it also has each oxide's UMF and the glaze metrics. Undefined values are blank.

`batch` and `target` export a weigh sheet with the columns `role`, `name`, `amount`, `unit`, `contributions` and `reason`. With `--water` or `--sg`, a last `water` row gives the water still to add. Chemistry is not included.

## Compare: see what's different between source recipes

```bash
uv run umf compare glaze-a.txt glaze-b.txt
uv run umf compare glaze-a.txt glaze-b.txt recipes/glaze-c.source.json --analysis
```

Compare accepts two or more sources in the same formats as `inspect`. It shows ingredients, dry-base UMF, and glaze metrics side-by-side. With `--analysis`, it also compares Mole %, Weight %, and formula weight. Each delta is the later recipe's value minus the first recipe's value; percentage deltas are in percentage points. Ingredient amounts are shown per 100 parts of dry base (additions are scaled by the same factor and shown separately). Recipes without a positive base total are left unscaled. Additions do not contribute to chemistry. Undefined numbers are shown as `—`; a nonempty oxide analysis with no flux cannot be normalized to UMF.

## Glaze chemistry metrics

`inspect --umf`, `inspect --analysis`, `compare`, `batch --umf`, and the blend commands with `--umf` include the following metrics for the dry base (excluding additions and stock-solution liquid). The batch comparison shows both source and result values; these metrics do not affect the solver's tolerance check.

- **SiO2:Al2O3** and **R2O:RO** are molar ratios. R2O sums Li2O, Na2O and K2O; RO sums MgO, CaO, SrO, BaO and ZnO. A zero or near-zero denominator gives `nan` (undefined).
- **Seger groups:** The bundled database includes P2O5, ZrO2, SnO2, CoO, CuO, MnO, NiO and Cr2O3. The summary includes P2O5 and the opacifiers ZrO2 and SnO2 in the RO2 (glass former/opacifier) group and the five colorant oxides in Other. They do not count toward flux unity. This keeps the solver's existing flux set rather than adopting broader traditional or extended groups.
- **Stull region:** Uses flux-normalized SiO2 (x) and Al2O3 (y) in the [Stull overlay](https://derekphilipau.github.io/ceramic-chemistry-visualization/charts/) to report matte, satin (semi-matte), glossy, or unmelted (unfused or under-fired). The separate crazing region can overlap these surfaces. Metrics report `undefined` for missing or non-finite coordinates, zero flux, or points outside the chart (SiO2 0.6–7.2, Al2O3 0.08–1.0). The chart is a guide for a cone 11 glaze with 0.3 K2O and 0.7 CaO in unity, not a guarantee of finish, firing temperature, or clay-body fit.
- **Loss on ignition (LOI, %):** `sum(dry_amount * material_LOI) / sum(dry_amount)`. A custom analysis can specify `material_LOI` directly; otherwise it is estimated as `max(0, 100 - sum(modeled oxide wt%))`. The bundled `umf_data/data.csv` has no explicit LOI column. Its `Total` usually matches the oxide sum, but is blank for Rutile and differs by 0.01 for two other materials, so the estimate uses the oxide columns directly (blank entries contribute zero). Totals above 100% contribute zero estimated LOI. Any unreported oxides also look like loss in this estimate.
- **Coefficient of expansion (COE, in units of 10⁻⁷ per degree Celsius, displayed as `x 10^-7/C`):** linear fired-glaze estimate using [Ron Roy's supplemented English & Turner factors](https://www.brackers.com/wp-content/uploads/2013/04/2013-glaze-course-book-2.pdf). Normalize the fired oxide weights to 100 wt%, multiply each oxide's percentage by its factor, sum the products, then divide by 10 to convert the table's 10⁻⁸/°C to 10⁻⁷/°C. COE is undefined if there are no fired oxides or a present oxide has no factor. The source table cautions that its negative B2O3 factor is for glazes below 15 wt% B2O3. Use COE to compare glazes, not as a substitute for measuring expansion or testing glaze fit.

The database uses representative analyses, not supplier specifications. For example, [Bone Ash](https://digitalfire.com/material/bone+ash) is modeled as 55.82% CaO and 42.39% P2O5, [Zircopax](https://digitalfire.com/material/zircopax) as 32.79% SiO2 and 67.21% ZrO2, and manganese dioxide as its MnO weight equivalent. The COE model has Roy factors for P2O5, ZrO2 and SnO2; it does not substitute Roy's MnO2 factor for MnO or guess factors for the other new colorant oxides.

## Python API

```python
from umf import Batch, Recipe, Studio, UmfError

studio = Studio.load("my-studio")
recipe = Recipe.load("glaze.txt")
try:
    print(studio.resolve("Potash Feldspar", provider=recipe.provider))
    inspection = studio.inspect(recipe, include_umf=True)
    batch: Batch = studio.make_batch(recipe, weight="1000g")
    print(inspection.source_metrics)
    print(batch.umf_metrics(studio.db))
    for line, amount in batch.scaled_lines():
        print(line.role, line.name, amount, batch.weight_unit)
except UmfError as exc:
    print(exc)
```

`Recipe.base_lines` and `Recipe.addition_lines` keep the source formula separate; `Recipe.save(path)` saves it. `Studio.inspect` and `Studio.make_batch` can also take a URL or file directly. `make_batch` also accepts `weight_mode`, `water`, `sg` and `powder_density`; `Batch.dry_weight()` and `Batch.slurry()` return the scaled results. `Batch.materials()` reports canonical dry base amounts before scaling, and `Batch.umf_comparison` exposes the per-oxide comparison. The library raises typed `UmfError` subclasses instead of exiting the process.

`studio.set_price("Custer", "4.50/kg")` saves a unit price. `batch.cost(studio.inventory)` returns a `BatchCost` with `ingredient_costs` keyed by studio stock name, `total_cost`, `cost_per_kg_dry`, and `unpriced_materials`. With unscaled recipe parts, `ingredient_costs` is empty and `total_cost` is `None`; `cost_per_kg_dry` is available when there is dry weight and at least one price. For a partially priced batch, the numbers cover only priced ingredients.

`studio.library` is a `RecipeLibrary` with `save(recipe, name=...)`, `list()`, `get(name)`, `search(...)`, and `remove(name)`.

Use `studio.add_custom_material(name, oxides, loi=None, notes="")` to save a custom analysis, where `oxides` maps oxide names to weight percentages. `studio.get_custom_material(name)` returns the saved analysis or `None`; `studio.list_custom_materials()` lists the analyses; `studio.remove_custom_material(name)` returns whether an analysis was removed. Pass `save=False` to add or remove in memory only, or call `studio.save()` to persist those changes later.

`UMFMetrics` exposes `sio2_al2o3`, `r2o_ro`, `loi`, `coe`, `coe_model` and `coe_units`. With `include_umf=True`, source metrics are available on `RecipeInspection.source_metrics`. A batch comparison also exposes `source_metrics` and `result_metrics`. To calculate metrics for canonical material amounts directly, use `calculate_umf_metrics(db, materials)`.

```python
from umf import OxideAnalysis, calculate_oxide_analysis

analysis: OxideAnalysis = calculate_oxide_analysis(studio.db, {"Custer": 40, "Flint": 30, "Whiting": 20, "EPK": 10})
print(analysis.umf, analysis.mole_percent, analysis.weight_percent, analysis.formula_weight)
```

`calculate_oxide_analysis(db, materials)` takes canonical dry-base material amounts. It returns empty oxide maps and zero formula weight if there are no modeled oxides, and raises `DatabaseError` for a nonempty analysis without flux. Formula weight is the sum of each UMF coefficient times its oxide's molar mass.

Use `Studio.solve_target_umf` to make a batch directly from oxide moles:

```python
batch = studio.solve_target_umf(
    {"SiO2": 3.5, "Al2O3": 0.4, "CaO": 0.7, "K2O": 0.3},
    weight="500g", max_materials=5, tolerance=0.1,
)
print(batch.umf_comparison)
```

Use the blend functions with `Recipe` objects, paths, or URL strings:

```python
from umf import biaxial_blend, line_blend, triaxial_blend

line = line_blend("glaze-a.txt", "glaze-b.txt", steps=5)
triangle = triaxial_blend("glaze-a.txt", "glaze-b.txt", "glaze-c.txt", steps=5)
grid = biaxial_blend("a.txt", "b.txt", "c.txt", "d.txt", rows=4, cols=6)
print(line[2].weights, line[2].recipe.base_lines, line[2].metrics)
```

All three return a list of `BlendPoint` objects. `weights` are fractions in A/B(/C/D) order, and `index`, `row`, and `col` are zero-based (`row` and `col` are set only for triaxial and biaxial points). Pass `studio=studio` to use a specific studio for chemistry, or `include_umf=False` to skip `umf_rows`, `flux_moles`, and `metrics`.

## Tests

```bash
UV_CACHE_DIR=.uv-cache uv run --no-sync python -m unittest discover -s tests -v
```
