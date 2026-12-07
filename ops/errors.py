"""Error envelope shared by every contract op."""


class OpsError(Exception):
    def __init__(self, code, message, hint=None, family=None, op=None, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.family = family
        self.op = op
        self.extra = extra

    def envelope(self):
        error = {"code": self.code, "message": self.message}
        if self.hint:
            error["hint"] = self.hint
        if self.family:
            error["family"] = self.family
        if self.op:
            error["op"] = self.op
        error.update(self.extra)
        return {"ok": False, "error": error}
