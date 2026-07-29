FROM mcr.microsoft.com/playwright/python:v1.58.0-jammy

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-api.txt ./
RUN pip install --no-cache-dir -r requirements-api.txt

COPY notebooklm_api.py notebooklm_ui.py notebook_auth_runtime.py notebook_auth_store.py ./

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=5 \
  CMD curl -fsS http://127.0.0.1:8001/health || exit 1

CMD ["python3", "-m", "uvicorn", "notebooklm_api:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
