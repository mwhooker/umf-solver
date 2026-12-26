class UmfError(Exception):
    """Base class for errors reported by umf-solver."""


class DatabaseError(UmfError):
    pass


class RecipeImportError(UmfError):
    pass


class ResolutionError(UmfError):
    pass


class SolverError(UmfError):
    def __init__(
        self, message: str, *, outside_tolerance: list[str] | None = None, comparison: str | None = None
    ) -> None:
        super().__init__(message)
        self.outside_tolerance = outside_tolerance if outside_tolerance is not None else []
        self.comparison = comparison


class ValidationError(UmfError):
    pass
