// nnir-data — сервис данных NNIR: Postgres, авторизация, артефакты
// (постеры/кадры/превью), метаданные файлов и стриминг.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/olokreaz/nnir/data/internal/api"
	"github.com/olokreaz/nnir/data/internal/config"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/media"
	"github.com/olokreaz/nnir/data/internal/torrent"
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

	// Две базы: своя (nnir_media) — обязательна, общая (nnir_core) — только для
	// режима без зеркала. С зеркалом data обходится без чужой базы целиком.
	var pool *pgxpool.Pool
	if cfg.DatabaseURL != "" {
		var err error
		pool, err = db.Open(ctx, cfg.DatabaseURL, 20)
		if err != nil {
			log.Error("postgres", "err", err)
			os.Exit(1)
		}
		defer pool.Close()
		if err := db.Migrate(ctx, pool); err != nil {
			log.Error("миграции", "err", err)
			os.Exit(1)
		}
		log.Info("схема nnir_core применена")
	} else {
		log.Info("NNIR_DATABASE_URL не задан — работаем только со своей базой")
	}

	var mstore *db.MediaStore
	if cfg.MediaDBURL != "" {
		var err error
		mstore, err = db.OpenMedia(ctx, cfg.MediaDBURL, 8)
		if err != nil {
			log.Error("nnir_media не поднялась", "err", err)
			os.Exit(1)
		}
		defer mstore.Pool.Close()
		log.Info("база nnir_media подключена")
	}
	if pool == nil && mstore == nil {
		log.Error("нужна хотя бы одна база: NNIR_MEDIA_DB_URL или NNIR_DATABASE_URL")
		os.Exit(1)
	}

	var store *db.Store
	if pool != nil {
		store = db.NewStore(pool)
		if mstore != nil {
			store.Mirror = mstore // в режиме без зеркала записи идут в core
		}
	}

	srv := api.New(cfg, store, log)
	mediaPaths := media.Paths{FFmpeg: cfg.FFmpegPath, FFprobe: cfg.FFprobePath, Streams: cfg.StreamsDir}
	if mstore != nil {
		srv.SetJobs(db.NewJobs(pool, mstore))
		srv.SetTasks(db.NewTasks(pool, mstore))
		srv.SetAssets(mstore)
	}

	// Торрент-движок: aria2c живёт в этом же контейнере, файлы пишет data.
	if cfg.TorrentEnabled {
		port := "6801"
		if u, err := url.Parse(cfg.Aria2RPC); err == nil && u.Port() != "" {
			port = u.Port()
		}
		if cfg.Aria2Spawn {
			proc, err := torrent.SpawnAria2(ctx, cfg.Aria2Bin, port, cfg.Aria2Secret, "")
			if err != nil {
				log.Warn("aria2c не запустился — заказы будут падать с понятной ошибкой", "err", err)
			} else {
				defer func() {
					_ = proc.Kill()
				}()
				log.Info("aria2 RPC запущен", "port", port)
			}
		}
		rpc := torrent.NewRPC(cfg.Aria2RPC, cfg.Aria2Secret)
		srv.SetTorrent(rpc)
		// Очередь скачивания: своя база, если она есть (шаг 2 разделения).
		var tasks torrent.TaskStore
		if mstore != nil {
			tasks = db.NewTasks(pool, mstore)
		} else {
			tasks = store
		}
		worker := &torrent.Worker{
			Store: tasks, RPC: rpc, Paths: mediaPaths, Log: log, HLS: cfg.HLSEnabled,
			StallTime: time.Duration(cfg.StallSeconds) * time.Second,
		}
		go worker.Run(ctx)
	}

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
