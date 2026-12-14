"""Entry point:  uvicorn app:app --host 0.0.0.0 --port 8000"""
from quotagw.web import create_app

app = create_app()
