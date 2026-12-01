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
	}
	if cfg.DatabaseURL == "" {
		return cfg, fmt.Errorf("NNIR_DATABASE_URL не задан")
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
