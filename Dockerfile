FROM node:22-slim AS ocr-builder
WORKDIR /build
COPY package.json package-lock.json vite.config.js ./
COPY scripts ./scripts
COPY frontend/ocr ./frontend/ocr
COPY tests/ocr_worker.test.mjs ./tests/ocr_worker.test.mjs
RUN npm ci --no-audit --no-fund && npm run build:ocr \
    && node --experimental-vm-modules --test tests/ocr_worker.test.mjs

FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend ./backend
COPY migrations ./migrations
COPY templates ./templates
COPY frontend ./frontend
COPY --from=ocr-builder /build/frontend/ocr-dist ./frontend/ocr-dist
EXPOSE 8000
CMD ["sh", "-c", "uvicorn backend.app:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
