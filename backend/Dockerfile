FROM python:3.12-slim AS api
WORKDIR /srv

# «Мозг» — только Python: ни ffmpeg, ни aria2, ни диска с файлами.
# Всё это живёт в data-сервисе, поэтому образ получается маленьким, а сам api
# можно поставить на любой сервер (он знает лишь NNIR_DATA_URL/NNIR_DATA_TOKEN).
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Код бэкенда целиком: перечислять модули по одному — забыть новый при
# следующем добавлении и упасть на импорте.
COPY backend/*.py ./

ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
