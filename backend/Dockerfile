FROM python:3.12-slim AS api
WORKDIR /srv
# aria2 — торрент-клиент (поток «Заказать»), ffmpeg — превью-кадры и кодирование.
RUN apt-get update && apt-get install -y --no-install-recommends \
        aria2 ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# Каталог копируем рядом с app.py — seed заполнит БД при первом старте.
# Код бэкенда целиком (app.py, omdb.py, shikimori.py, wikidata.py,
# kinopoisk.py, trackers.py, downloader.py): перечислять по одному — значит
# забыть новый модуль при следующем добавлении, и контейнер падает импортом.
COPY backend/*.py ./
COPY site/public/catalog.json ./catalog.json
# БД живёт в /srv/data (volume), задано через NNIR_DB в compose.
ENV NNIR_DB=/srv/data/data.db
# print() в контейнере — без буферизации, иначе логи воркера не видны.
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]