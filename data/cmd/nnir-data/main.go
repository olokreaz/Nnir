// nnir-data — сервис данных NNIR: Postgres, авторизация, артефакты
// (постеры/кадры/превью), метаданные файлов и стриминг.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/olokreaz/nnir/data/internal/api"
	"github.com/olokreaz/nnir/data/internal/config"
	"github.com/olokreaz/nnir/data/internal/db"
)

func main() {
	cfg, err := config.Load()
	if err != nil {
		panic(err)
	}
	log := newLogger(cfg.LogLevel)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	// Каталоги артефактов.
	for _, dir := range []string{cfg.MediaDir, cfg.StreamsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			log.Error("не удалось создать каталог", "dir", dir, "err", err)
			os.Exit(1)
		}
	}

	pool, err := db.Open(ctx, cfg.DatabaseURL, 20)
	if err != nil {
		log.Error("postgres", "err", err)
		os.Exit(1)
	}
	defer pool.Close()

	if err := db.Migrate(ctx, pool); err != nil {
		log.Error("миграции", "err", err)
		os.Exit(1)
	}
	log.Info("схема применена")

	store := db.NewStore(pool)
	srv := api.New(cfg, store, log)

	if cfg.InternalToken == "" {
		log.Warn("NNIR_DATA_TOKEN не задан — /internal/* отвечает 503")
	}

	srv.RunJobs(ctx, cfg.JobWorkers)

	httpSrv := &http.Server{
		Addr:              cfg.Addr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 15 * time.Second,
		IdleTimeout:       120 * time.Second,
	}

	go func() {
		log.Info("nnir-data слушает", "addr", cfg.Addr, "streams", cfg.StreamsDir, "media", cfg.MediaDir)
		if err := httpSrv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("http", "err", err)
			stop()
		}
	}()

	<-ctx.Done()
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if err := httpSrv.Shutdown(shutdownCtx); err != nil {
		log.Warn("shutdown", "err", err)
	}
	log.Info("nnir-data остановлен")
}

func newLogger(level string) *slog.Logger {
	var lvl slog.Level
	switch level {
	case "debug":
		lvl = slog.LevelDebug
	case "warn":
		lvl = slog.LevelWarn
	case "error":
		lvl = slog.LevelError
	default:
		lvl = slog.LevelInfo
	}
	handler := slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: lvl})
	return slog.New(handler)
}

// marshalJSON без экранирования HTML — для кириллицы и тегов в описаниях.
func marshalJSON(v any) (string, error) {
	buf, err := json.Marshal(v)
	if err != nil {
		return "", err
	}
	return string(buf), nil
}
