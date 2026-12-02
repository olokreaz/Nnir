// Package config собирает настройки data-сервиса из окружения.
package config

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

type Config struct {
	Addr          string        // адрес HTTP-сервера
	DatabaseURL   string        // postgres://user:pass@host:5432/nnir
	MediaDBURL    string        // отдельная база nnir_media (пусто = зеркало выключено)
	BrainURL      string        // мозг: у него спрашиваем сессию (пусто = берём из своей БД)
	MediaDir      string        // корень артефактов (постеры, кадры, HLS)
	StreamsDir    string        // куда скачиваются фильмы (файлы заказов)
	InternalToken string        // общий секрет с backend (X-Data-Token)
	AdminEmail    string        // кому выдать админку при регистрации
	HLSEnabled    bool          // собирать HLS для несовместимых файлов
	FFmpegPath    string        // бинарь ffmpeg
	FFprobePath   string        // бинарь ffprobe
	JobWorkers    int           // сколько ffmpeg-задач выполнять одновременно
	JobPoll       time.Duration // как часто воркер смотрит в очередь
	PublicBase    string        // внешний адрес (для абсолютных ссылок в HLS)
	TrustCookies  bool          // сессия из cookie nnir_token (для браузера)
	CookieName    string
	CookieMaxAge  time.Duration
	SessionTTL    time.Duration // 0 = бессрочно, как в прежней SQLite-сессии
	LogLevel      string

	// Торрент-движок: качает data (файлы принадлежат данным), «мозг» только
	// ищет раздачу и создаёт заказ.
	TorrentEnabled bool
	Aria2RPC       string
	Aria2Secret    string
	Aria2Spawn     bool
	Aria2Bin       string
	StallSeconds   int
}

func env(key, def string) string {
	if v, ok := os.LookupEnv(key); ok && strings.TrimSpace(v) != "" {
		return v
	}
	return def
}

func envBool(key string, def bool) bool {
	v, ok := os.LookupEnv(key)
	if !ok || strings.TrimSpace(v) == "" {
		return def
	}
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "1", "true", "yes", "on":
		return true
	case "0", "false", "no", "off":
		return false
	}
	return def
}

func envInt(key string, def int) int {
	if v, ok := os.LookupEnv(key); ok {
		if n, err := strconv.Atoi(strings.TrimSpace(v)); err == nil {
			return n
		}
	}
	return def
}

// Load читает окружение. Обязателен только NNIR_DATABASE_URL —
// остальное имеет разумные значения для docker-compose.
func Load() (Config, error) {
	cfg := Config{
		Addr:          env("NNIR_DATA_ADDR", ":8100"),
		DatabaseURL:   env("NNIR_DATABASE_URL", ""),
		MediaDBURL:    env("NNIR_MEDIA_DB_URL", ""),
		BrainURL:      strings.TrimRight(env("NNIR_BRAIN_URL", ""), "/"),
		MediaDir:      env("NNIR_MEDIA_DIR", "/srv/media"),
		StreamsDir:    env("NNIR_STREAMS", "/srv/streams"),
		InternalToken: env("NNIR_DATA_TOKEN", ""),
		AdminEmail:    strings.ToLower(env("NNIR_ADMIN_EMAIL", "")),
		HLSEnabled:    envBool("NNIR_HLS", true),
		FFmpegPath:    env("NNIR_FFMPEG", "ffmpeg"),
		FFprobePath:   env("NNIR_FFPROBE", "ffprobe"),
		JobWorkers:    envInt("NNIR_JOB_WORKERS", 2),
		JobPoll:       time.Duration(envInt("NNIR_JOB_POLL_MS", 700)) * time.Millisecond,
		PublicBase:    env("NNIR_PUBLIC_BASE", ""),
		TrustCookies:  envBool("NNIR_TRUST_COOKIES", true),
		CookieName:    env("NNIR_COOKIE", "nnir_token"),
		CookieMaxAge:  30 * 24 * time.Hour,
		SessionTTL:    time.Duration(envInt("NNIR_SESSION_TTL_H", 0)) * time.Hour,
		LogLevel:      env("NNIR_LOG_LEVEL", "info"),

		TorrentEnabled: envBool("NNIR_TORRENT", true),
		Aria2RPC:       env("NNIR_ARIA2_RPC", "http://127.0.0.1:6801/jsonrpc"),
		Aria2Secret:    env("NNIR_ARIA2_SECRET", "nnir"),
		Aria2Spawn:     envBool("NNIR_ARIA2_SPAWN", true),
		Aria2Bin:       env("NNIR_ARIA2_BIN", "aria2c"),
		StallSeconds:   envInt("NNIR_STALL_SECONDS", 90),
	}
	// Нужна хотя бы одна база. Со своей (nnir_media) общая nnir_core не нужна:
	// задачи, работы, артефакты и кеш торрентов живут там.
	if cfg.DatabaseURL == "" && cfg.MediaDBURL == "" {
		return cfg, fmt.Errorf("не задана ни одна база: нужен NNIR_MEDIA_DB_URL (или NNIR_DATABASE_URL)")
	}
	var err error
	if cfg.MediaDir, err = filepath.Abs(cfg.MediaDir); err != nil {
		return cfg, err
	}
	if cfg.StreamsDir, err = filepath.Abs(cfg.StreamsDir); err != nil {
		return cfg, err
	}
	return cfg, nil
}
