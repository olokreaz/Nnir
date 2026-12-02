# data-сервис: Go + ffmpeg. В образе нет ни Python, ни Node — только то,
# что нужно для данных: Postgres-клиент, ffmpeg/ffprobe и сам бинарь.
FROM golang:1.27-alpine AS build
WORKDIR /src

COPY data/go.mod data/go.sum ./
RUN go mod download

COPY data/ ./
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/nnir-data ./cmd/nnir-data \
 && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/nnir-migrate ./cmd/nnir-migrate

FROM alpine:3.22
RUN apk add --no-cache ffmpeg aria2 ca-certificates tzdata

COPY --from=build /out/nnir-data /usr/local/bin/nnir-data
# Перенос старой SQLite: `docker compose run --rm data nnir-migrate -sqlite /legacy/data.db ...`
COPY --from=build /out/nnir-migrate /usr/local/bin/nnir-migrate

ENV NNIR_DATA_ADDR=:8100 \
    NNIR_MEDIA_DIR=/srv/media \
    NNIR_STREAMS=/srv/streams

EXPOSE 8100
# CMD, а не ENTRYPOINT: тогда `docker compose run data nnir-migrate …` подменяет
# команду целиком и запускает мигратор, а не сервис с лишним аргументом.
CMD ["/usr/local/bin/nnir-data"]
