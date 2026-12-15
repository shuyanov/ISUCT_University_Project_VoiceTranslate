class ApiError(Exception):
    """Ошибка, которую можно вернуть клиенту без внутренних деталей."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
