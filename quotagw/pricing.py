"""$ cost per request. Prices are USD per 1M tokens, set in config.yaml:

  pricing:
    gpt-4o-mini: {input: 0.15, output: 0.60}

Keys can be the deployment's provider model name or the public alias.
Unknown models cost 0 (tokens are still counted).
"""


class Pricing:
    def __init__(self, table: dict | None = None):
        self.table = table or {}

    def rates(self, *names: str) -> tuple[float, float]:
        """$ per input token, $ per output token for the first priced name."""
        for n in names:
            p = self.table.get(n)
            if p:
                return float(p.get("input", 0)) / 1_000_000, float(p.get("output", 0)) / 1_000_000
        return 0.0, 0.0

    def cost(self, prompt: int, completion: int, *names: str) -> float:
        for n in names:
            p = self.table.get(n)
            if p:
                return (prompt * float(p.get("input", 0)) + completion * float(p.get("output", 0))) / 1_000_000
        return 0.0
