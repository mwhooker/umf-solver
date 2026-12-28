FLUXES_DEFAULT = ["Li2O", "Na2O", "K2O", "MgO", "CaO", "SrO", "BaO", "ZnO"]

# Default target set for substitution (tune as you like)
R2O_OXIDES = ("Li2O", "Na2O", "K2O")
DEFAULT_TARGETS = ["SiO2", "Al2O3", "B2O3", "CaO", "R2O"]

DEFAULT_POWDER_DENSITY = 2.6  # g/cm³; water is taken as 1 g/mL
GRAMS_PER_UNIT = {"g": 1.0, "kg": 1000.0, "oz": 28.349523125, "lb": 453.59237}

COE_MODEL = "English & Turner (supplemented)"
COE_UNITS = "x 10^-7/C"
# Linear expansion factors in 10⁻⁸/°C per oxide wt% from Ron Roy's 2013
# Glaze Doctor course table. Its manganese factor is for MnO2, not MnO.
# https://www.brackers.com/wp-content/uploads/2013/04/2013-glaze-course-book-2.pdf
ENGLISH_TURNER_COE_FACTORS = {
    "SiO2": 0.50,
    "B2O3": -6.53,
    "Al2O3": 1.40,
    "Li2O": 7.45,
    "Na2O": 41.60,
    "K2O": 39.00,
    "MgO": 4.50,
    "CaO": 16.30,
    "SrO": 13.50,
    "BaO": 14.00,
    "ZnO": 7.00,
    "Fe2O3": 10.40,
    "TiO2": 10.60,
    "P2O5": 7.45,
    "ZrO2": 2.30,
    "SnO2": 3.65,
}

INTERNAL_SLACK_WEIGHTS = {"SiO2": 3.0, "Al2O3": 3.0, "B2O3": 2.0, "CaO": 2.0, "R2O": 2.0}
