FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so code changes reuse this layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Media_Files is a PersistentVolume in Kubernetes.
RUN useradd --uid 1000 --create-home appuser \
    && mkdir -p Media_Files staticfiles \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8100

# uvicorn, not gunicorn: the chat endpoint streams over SSE (see _README_DOCS/NEXORA_AI.md).
CMD ["uvicorn", "nexora_ai.asgi:application", "--host", "0.0.0.0", "--port", "8100"]
