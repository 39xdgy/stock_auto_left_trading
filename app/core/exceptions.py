class StockUniverseUnavailableError(Exception):
    """Raised when the market-cap universe cache is missing and cannot be served."""

    def __init__(self, message: str = (
        "Stock universe is unavailable. Run POST /api/v1/universe/refresh "
        "to build it, then retry."
    )):
        self.message = message
        super().__init__(message)
