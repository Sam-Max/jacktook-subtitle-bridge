"""Domain errors mapped to JSON error responses by the HTTP layer."""


class BridgeError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


class RequestTooLarge(Exception):
    """Raised by the body-limit middleware before the request body is parsed."""
