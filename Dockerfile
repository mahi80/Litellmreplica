FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt duckdb "psycopg[binary]" redis tiktoken boto3 opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
COPY quotagw ./quotagw
COPY app.py config.example.yaml ./
ENV DATABASE_URL=sqlite:////data/app.db
VOLUME /data
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/healthz')"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
