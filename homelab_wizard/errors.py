class WizardError(Exception):
    """Erro que a página sabe explicar. `code` é a chave do texto em web/i18n."""

    def __init__(self, code, status=400, **params):
        super().__init__(f"{code} {params}" if params else code)
        self.code = code
        self.status = status
        self.params = {k: str(v) for k, v in params.items()}

    def as_dict(self):
        return {"error": self.code, "params": self.params}
