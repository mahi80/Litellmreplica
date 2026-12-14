from .sql import SQLStore


def make_store(url: str) -> SQLStore:
    """sqlite:///app.db | duckdb:///app.duckdb | duckdb:///:memory: | postgresql://user:pw@host/db"""
    return SQLStore(url)


__all__ = ["SQLStore", "make_store"]
