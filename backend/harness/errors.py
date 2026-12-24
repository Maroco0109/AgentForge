"""Errors whose text is meant for the user."""


class ServiceError(Exception):
    """A request that cannot be done now. `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status
