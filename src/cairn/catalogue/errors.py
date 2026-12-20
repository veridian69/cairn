"""The catalogue's storage error, shared by every backend."""


class CatalogueStorageError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"catalogue storage error: {code}")
