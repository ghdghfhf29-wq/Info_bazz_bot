FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY tenderbot ./tenderbot
RUN pip install --no-cache-dir . \
    && python -m tenderbot.export_demo /app/demo.html \
    && useradd --create-home bot \
    && mkdir -p /app/data \
    && chown bot:bot /app/data
USER root
CMD ["sh", "-c", "chown bot:bot /app/data && exec su -s /bin/sh bot -c 'python -m tenderbot.railway_start'"]
