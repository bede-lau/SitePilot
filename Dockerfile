FROM node:24-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
ENV VITE_PUBLIC_DEMO=1
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/backend
COPY backend/requirements-public-demo.txt ./
RUN pip install --no-cache-dir -r requirements-public-demo.txt
COPY backend/app/ ./app/
COPY --from=frontend /build/dist /srv/frontend/dist
USER 10001:10001
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn app.public_demo:app --host 0.0.0.0 --port \"${PORT:-8080}\""]
