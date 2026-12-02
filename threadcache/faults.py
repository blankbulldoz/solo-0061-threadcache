class Problem(ValueError):
    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status

    def body(self):
        return {'error': self.code, 'message': str(self)}
