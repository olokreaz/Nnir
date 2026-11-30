# ===== Стадия 1: сборка Angular-приложения (браузер + серверный бандл) =====
FROM node:22-alpine AS build
WORKDIR /app

# Кэш npm: сначала только package-файлы
COPY site/package.json site/package-lock.json ./
RUN npm ci --no-audit --no-fund

# Исходники и сборка (SSR: dist/site/browser + dist/site/server)
COPY site/ ./
RUN npm run build

# ===== Стадия 2: Node-сервер с SSR =====
# Node нужен, потому что страницы рендерятся на сервере: HTML собирается на
# каждый запрос с данными из БД, браузер получает готовую разметку и гидрирует её.
# Зависимости в рантайме не нужны: esbuild кладёт express и Angular в server.mjs.
FROM node:22-alpine
WORKDIR /app
ENV NODE_ENV=production \
    PORT=4000 \
    NNIR_API_BASE=http://api:8000

COPY --from=build /app/dist/site/ ./dist/site/

# /api и /posters Node-сервер проксирует на FastAPI (см. site/src/server.ts).
EXPOSE 4000
CMD ["node", "dist/site/server/server.mjs"]
