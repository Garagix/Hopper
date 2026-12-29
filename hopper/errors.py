"""Fehler, deren Text für Menschen gedacht ist. Die API gibt ihn unverändert aus."""


class UserError(ValueError):
    pass


class NotFoundError(UserError):
    pass
