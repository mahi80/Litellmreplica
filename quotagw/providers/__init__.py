"""Provider adapters (OpenAI-compatible, Azure, Anthropic, Gemini, Bedrock) and the router."""
from .common import Deployment, ProviderError
from .openai import embed
from .router import PROVIDERS, Router

__all__ = ["Deployment", "ProviderError", "Router", "PROVIDERS", "embed"]
