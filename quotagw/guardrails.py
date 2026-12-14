"""Pre-call guardrails: PII masking (India-focused) and blocked terms.

config.yaml:
  guardrails:
    mask_pii: true                 # email, phone, PAN, Aadhaar, card numbers
    blocked_terms: ["internal-only"]
"""
import re


class GuardrailViolation(Exception):
    pass


PII_PATTERNS = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){13,16}\b")),
    ("AADHAAR", re.compile(r"\b[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("PHONE", re.compile(r"(?:\+91[ -]?|\b0)?\b[6-9]\d{9}\b")),
]


def mask_pii(text: str) -> str:
    for label, rx in PII_PATTERNS:
        text = rx.sub(f"[{label}]", text)
    return text


class Guardrails:
    def __init__(self, cfg: dict | None = None):
        cfg = cfg or {}
        self.mask = bool(cfg.get("mask_pii", False))
        self.blocked = [t.lower() for t in cfg.get("blocked_terms", [])]

    def _text(self, t: str) -> str:
        low = t.lower()
        for term in self.blocked:
            if term in low:
                raise GuardrailViolation("Message contains a blocked term")
        return mask_pii(t) if self.mask else t

    def apply(self, messages: list[dict]) -> list[dict]:
        """Checks user and tool-result text (plain strings and text parts of multimodal content)."""
        out = []
        for m in messages:
            c = m.get("content")
            if m.get("role") in ("user", "tool"):
                if isinstance(c, str):
                    c = self._text(c)
                elif isinstance(c, list):
                    c = [{**p, "text": self._text(p.get("text", ""))} if isinstance(p, dict) and p.get("type") == "text"
                         else p for p in c]
            out.append({**m, "content": c})
        return out
