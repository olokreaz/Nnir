// Package db — подключение к Postgres и миграции схемы.
package db

import (
	"context"
	_ "embed"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

//go:embed schema.sql
var schemaSQL string

// Open создаёт пул соединений и проверяет, что база отвечает.
func Open(ctx context.Context, url string, maxConns int32) (*pgxpool.Pool, error) {
	cfg, err := pgxpool.ParseConfig(url)
	if err != nil {
		return nil, fmt.Errorf("разбор NNIR_DATABASE_URL: %w", err)
	}
	if maxConns > 0 {
		cfg.MaxConns = maxConns
	}
	cfg.ConnConfig.RuntimeParams["application_name"] = "nnir-data"

	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	pingCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if err := pool.Ping(pingCtx); err != nil {
		pool.Close()
		return nil, fmt.Errorf("postgres недоступен: %w", err)
	}
	return pool, nil
}

// Migrate применяет схему. Схема идемпотентна (IF NOT EXISTS), поэтому
// версионирование сведено к записи версии: на пустой базе всё создаётся
// одним прогоном, на существующей — докатывается недостающее.
func Migrate(ctx context.Context, pool *pgxpool.Pool) error {
	// Advisory lock: несколько реплик сервиса не должны мигрировать одновременно.
	conn, err := pool.Acquire(ctx)
	if err != nil {
		return err
	}
	defer conn.Release()

	if _, err := conn.Exec(ctx, "SELECT pg_advisory_lock(78211001)"); err != nil {
		return err
	}
	defer conn.Exec(ctx, "SELECT pg_advisory_unlock(78211001)") //nolint:errcheck

	if _, err := conn.Exec(ctx, `
		CREATE TABLE IF NOT EXISTS schema_migrations (
			version    INTEGER PRIMARY KEY,
			applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
		)`); err != nil {
		return err
	}

	if _, err := conn.Exec(ctx, schemaSQL); err != nil {
		return fmt.Errorf("применение схемы: %w", err)
	}
	// Догоняем колонки, появившиеся позже: CREATE TABLE IF NOT EXISTS уже
	// существующую таблицу не меняет, поэтому новые поля добавляем отдельно.
	for _, patch := range []string{
		`ALTER TABLE users ADD COLUMN IF NOT EXISTS banned BOOLEAN NOT NULL DEFAULT FALSE`,
	} {
		if _, err := conn.Exec(ctx, patch); err != nil {
			return fmt.Errorf("патч схемы: %w", err)
		}
	}
	_, err = conn.Exec(ctx, `INSERT INTO schema_migrations (version) VALUES (1) ON CONFLICT DO NOTHING`)
	return err
}

// Tx выполняет fn в транзакции с откатом при ошибке.
func Tx(ctx context.Context, pool *pgxpool.Pool, fn func(tx pgx.Tx) error) error {
	tx, err := pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx) //nolint:errcheck // после Commit это no-op
	if err := fn(tx); err != nil {
		return err
	}
	return tx.Commit(ctx)
}
