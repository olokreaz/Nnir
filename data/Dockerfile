# data-сервис: Go + ffmpeg. В образе нет ни Python, ни Node — только то,
# что нужно для данных: Postgres-клиент, ffmpeg/ffprobe и сам бинарь.
FROM golang:1.27-alpine AS build
WORKDIR /src

COPY data/go.mod data/go.sum ./
RUN go mod download

COPY data/ ./
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/nnir-data ./cmd/nnir-data

FROM alpine:3.22
RUN apk add --no-cache ffmpeg ca-certificates tzdata && adduser -D -H -u 10001 nnir

COPY --from=build /out/nnir-data /usr/local/bin/nnir-data

ENV NNIR_DATA_ADDR=:8100 \
    NNIR_MEDIA_DIR=/srv/media \
    NNIR_STREAMS=/srv/streams

USER nnir
EXPOSE 8100
ENTRYPOINT ["/usr/local/bin/nnir-data"]
