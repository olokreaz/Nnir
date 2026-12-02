// nnir-migrate — переносит старую SQLite-базу NNIR в Postgres data-сервиса.
//
// Что переносится: пользователи и сессии, каталог (OMDB-ответ и резолв IMDb
// теперь живут на самом тайтле), избранное, комментарии, прогресс, лента,
// заказы вместе с сериями, журнал наполнения и кеш «заглянуть в торрент».
// Кеши поиска в SQLite (search_cache/torrent_cache) не переносятся: это
// короткоживущие кеши, их место — Redis.
//
// Постеры копируются из старой папки в NNIR_MEDIA_DIR/posters.
package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	_ "modernc.org/sqlite"
)

func main() {
	var (
		sqlitePath = flag.String("sqlite", "backend/data.db", "путь к старой SQLite-базе")
		pgURL      = flag.String("postgres", os.Getenv("NNIR_DATABASE_URL"), "postgres://…")
		postersIn  = flag.String("posters", "backend/posters", "старая папка постеров")
		mediaDir   = flag.String("media", os.Getenv("NNIR_MEDIA_DIR"), "корень артефактов data-сервиса")
	)
	flag.Parse()
	if *pgURL == "" {
		log.Fatal("NNIR_DATABASE_URL не задан (или -postgres)")
	}

	ctx := context.Background()
	// Старую базу открываем только на чтение: она может лежать в примонтированном
	// read-only томе, да и писать в неё миграции незачем.
	dsn := *sqlitePath
	if !strings.HasPrefix(dsn, "file:") {
		abs, err := filepath.Abs(dsn)
		if err != nil {
			log.Fatalf("sqlite: %v", err)
		}
		dsn = "file:" + abs + "?mode=ro"
	}
	sdb, err := sql.Open("sqlite", dsn)
	if err != nil {
		log.Fatalf("sqlite: %v", err)
	}
	defer sdb.Close()

	pool, err := pgxpool.New(ctx, *pgURL)
	if err != nil {
		log.Fatalf("postgres: %v", err)
	}
	defer pool.Close()

	m := &migrator{ctx: ctx, src: sdb, dst: pool}

	// Порядок важен: сначала то, на что ссылаются внешние ключи.
	for _, step := range []struct {
		name string
		fn   func() (int, error)
	}{
		{"users", m.users},
		{"sessions", m.sessions},
		{"titles", m.titles},
		{"external_titles", m.externalTitles},
		{"favorites", m.favorites},
		{"comments", m.comments},
		{"watch_progress", m.watch},
		{"activity", m.activity},
		{"orders", m.orders},
		{"discover_seen", m.discoverSeen},
		{"discover_runs", m.discoverRuns},
		{"torrent_peek_cache", m.peek},
	} {
		n, err := step.fn()
		if err != nil {
			log.Fatalf("%s: %v", step.name, err)
		}
		fmt.Printf("%-20s %5d строк\n", step.name, n)
	}

	if *postersIn != "" && *mediaDir != "" {
		copied, err := copyPosters(*postersIn, filepath.Join(*mediaDir, "posters"))
		if err != nil {
			log.Printf("постеры: %v", err)
		} else {
			fmt.Printf("%-20s %5d файлов\n", "posters", copied)
		}
	}
	fmt.Println("готово")
}

type migrator struct {
	ctx context.Context
	src *sql.DB
	dst *pgxpool.Pool
}

// rows читает все строки запроса в срез map.
func (m *migrator) rows(query string) ([]map[string]any, error) {
	r, err := m.src.Query(query)
	if err != nil {
		if strings.Contains(strings.ToLower(err.Error()), "no such table") {
			return nil, nil // таблицы нет в старой базе — переносить нечего
		}
		return nil, err
	}
	defer r.Close()
	cols, err := r.Columns()
	if err != nil {
		return nil, err
	}
	var out []map[string]any
	for r.Next() {
		vals := make([]any, len(cols))
		ptrs := make([]any, len(cols))
		for i := range vals {
			ptrs[i] = &vals[i]
		}
		if err := r.Scan(ptrs...); err != nil {
			return nil, err
		}
		row := map[string]any{}
		for i, c := range cols {
			row[c] = vals[i]
		}
		out = append(out, row)
	}
	return out, r.Err()
}

func str(v any) string {
	switch t := v.(type) {
	case nil:
		return ""
	case []byte:
		return string(t)
	case string:
		return t
	default:
		return fmt.Sprint(t)
	}
}

func num(v any) float64 {
	switch t := v.(type) {
	case int64:
		return float64(t)
	case float64:
		return t
	case []byte:
		var f float64
		_, _ = fmt.Sscanf(string(t), "%f", &f)
		return f
	case string:
		var f float64
		_, _ = fmt.Sscanf(t, "%f", &f)
		return f
	}
	return 0
}

func boolean(v any) bool { return num(v) != 0 }

func (m *migrator) exec(q string, args ...any) error {
	_, err := m.dst.Exec(m.ctx, q, args...)
	return err
}

// execSkipOrphans — вставка, которая пропускает битые ссылки: в старой базе
// бывают сессии/избранное/заказы, указывающие на удалённых пользователей или
// тайтлы (внешние ключи там появились позже данных).
func (m *migrator) execSkipOrphans(q string, args ...any) error {
	_, err := m.dst.Exec(m.ctx, q, args...)
	if err == nil {
		return nil
	}
	msg := err.Error()
	if strings.Contains(msg, "violates foreign key") || strings.Contains(msg, "23503") {
		return nil
	}
	return err
}

func (m *migrator) users() (int, error) {
	rows, err := m.rows(`SELECT * FROM users`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.exec(`INSERT INTO users (id, name, email, password_hash, avatar_color, is_admin, created_at)
			VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (id) DO NOTHING`,
			str(r["id"]), str(r["name"]), str(r["email"]), str(r["password_hash"]),
			str(r["avatar_color"]), boolean(r["is_admin"]), ts(r["created_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) sessions() (int, error) {
	rows, err := m.rows(`SELECT * FROM sessions`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.execSkipOrphans(`INSERT INTO sessions (token, user_id, created_at) VALUES ($1,$2,$3)
			ON CONFLICT (token) DO NOTHING`, str(r["token"]), str(r["user_id"]), ts(r["created_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) titles() (int, error) {
	rows, err := m.rows(`SELECT * FROM titles`)
	if err != nil {
		return 0, err
	}
	omdb, _ := m.rows(`SELECT * FROM omdb_cache`)
	lookup, _ := m.rows(`SELECT * FROM title_lookup`)
	omdbBy := map[string]map[string]any{}
	for _, r := range omdb {
		omdbBy[str(r["title_id"])] = r
	}
	lookupBy := map[string]map[string]any{}
	for _, r := range lookup {
		lookupBy[str(r["title_id"])] = r
	}
	for _, r := range rows {
		id := str(r["id"])
		var omdbRaw any
		var omdbAt any
		if o, ok := omdbBy[id]; ok {
			body := str(o["omdb_json"])
			if json.Valid([]byte(body)) {
				omdbRaw = body
			}
			omdbAt = ts(o["fetched_at"])
		}
		var lookupID, lookupSrc any
		if l, ok := lookupBy[id]; ok {
			lookupID = str(l["imdb_id"])
			lookupSrc = str(l["source"])
		}
		var duration, seasons any
		if r["duration"] != nil {
			duration = int(num(r["duration"]))
		}
		if r["seasons"] != nil {
			seasons = int(num(r["seasons"]))
		}
		q := `INSERT INTO titles (id, title, year, genre, rating, category, description, poster, duration,
			seasons, added_at, cast_list, tags, awards, stills, ai_summary, featured, omdb, omdb_fetched_at,
			lookup_imdb_id, lookup_source)
			VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13::jsonb,$14::jsonb,$15::jsonb,$16,$17,
				$18::jsonb,$19,COALESCE($20,''),COALESCE($21,''))
			ON CONFLICT (id) DO NOTHING`
		if err := m.exec(q, id, str(r["title"]), int(num(r["year"])), str(r["genre"]), num(r["rating"]),
			str(r["category"]), str(r["description"]), str(r["poster"]), duration, seasons,
			ts(r["added_at"]), jsonOr(str(r["cast_json"]), "[]"), jsonOr(str(r["tags_json"]), "[]"),
			jsonOr(str(r["awards_json"]), "[]"), jsonOr(str(r["stills_json"]), "[]"),
			nullable(r["ai_summary"]), boolean(r["featured"]), omdbRaw, omdbAt, lookupID, lookupSrc); err != nil {
			return 0, fmt.Errorf("title %s: %w", id, err)
		}
	}
	return len(rows), nil
}

func (m *migrator) externalTitles() (int, error) {
	rows, err := m.rows(`SELECT * FROM external_titles`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.exec(`INSERT INTO external_titles (imdb_id, omdb, poster_local, fetched_at, source_query)
			VALUES ($1,$2::jsonb,$3,$4,$5) ON CONFLICT (imdb_id) DO NOTHING`,
			str(r["imdb_id"]), jsonOr(str(r["omdb_json"]), "{}"), str(r["poster_local"]),
			ts(r["fetched_at"]), str(r["source_query"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) favorites() (int, error) {
	rows, err := m.rows(`SELECT * FROM favorites`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.execSkipOrphans(`INSERT INTO favorites (user_id, title_id, created_at) VALUES ($1,$2,$3)
			ON CONFLICT DO NOTHING`, str(r["user_id"]), str(r["title_id"]), ts(r["created_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) comments() (int, error) {
	rows, err := m.rows(`SELECT * FROM comments`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.execSkipOrphans(`INSERT INTO comments (id, title_id, author_id, author_name, author_color, text, created_at, likes)
			VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (id) DO NOTHING`,
			str(r["id"]), str(r["title_id"]), str(r["author_id"]), str(r["author_name"]),
			str(r["author_color"]), str(r["text"]), ts(r["created_at"]), int(num(r["likes"]))); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) watch() (int, error) {
	rows, err := m.rows(`SELECT * FROM watch_progress`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		episode := int(num(r["episode"]))
		if episode < 1 {
			episode = 1
		}
		if err := m.execSkipOrphans(`INSERT INTO watch_progress (user_id, title_id, progress, episode, position, duration, updated_at)
			VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING`,
			str(r["user_id"]), str(r["title_id"]), int(num(r["progress"])), episode,
			int(num(r["position"])), int(num(r["duration"])), ts(r["updated_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) activity() (int, error) {
	rows, err := m.rows(`SELECT * FROM activity ORDER BY id`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.execSkipOrphans(`INSERT INTO activity (user_id, type, title_id, detail, created_at) VALUES ($1,$2,$3,$4,$5)`,
			str(r["user_id"]), str(r["type"]), str(r["title_id"]), str(r["detail"]), ts(r["created_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) orders() (int, error) {
	rows, err := m.rows(`SELECT * FROM downloads`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		episode := int(num(r["episode"]))
		if episode < 1 {
			episode = 1
		}
		q := `INSERT INTO orders (id, user_id, title_id, title, episode, source, magnet, status, progress,
			file_path, file_size, preview, error, created_at, updated_at, alternatives, torrent_size, files)
			VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16::jsonb,$17,$18::jsonb)
			ON CONFLICT (id) DO NOTHING`
		if err := m.execSkipOrphans(q, str(r["id"]), str(r["user_id"]), str(r["title_id"]), str(r["title"]), episode,
			str(r["source"]), str(r["magnet"]), str(r["status"]), num(r["progress"]), str(r["file_path"]),
			int64(num(r["file_size"])), str(r["preview"]), str(r["error"]), ts(r["created_at"]),
			ts(r["updated_at"]), jsonOr(str(r["alternatives_json"]), "[]"), int64(num(r["torrent_size"])),
			jsonOr(str(r["files_json"]), "[]")); err != nil {
			return 0, fmt.Errorf("order %s: %w", str(r["id"]), err)
		}
	}
	return len(rows), nil
}

func (m *migrator) discoverSeen() (int, error) {
	rows, err := m.rows(`SELECT * FROM discover_seen`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.exec(`INSERT INTO discover_seen (source, source_id, title_id, status, query, created_at)
			VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING`,
			str(r["source"]), str(r["source_id"]), str(r["title_id"]), str(r["status"]),
			str(r["query"]), ts(r["created_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) discoverRuns() (int, error) {
	rows, err := m.rows(`SELECT * FROM discover_runs ORDER BY id`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		var fin any
		if s := str(r["finished_at"]); s != "" {
			fin = s
		}
		if err := m.exec(`INSERT INTO discover_runs (started_at, finished_at, queries, found, added, skipped, errors)
			VALUES ($1,$2,$3,$4,$5,$6,$7)`,
			ts(r["started_at"]), fin, int(num(r["queries"])), int(num(r["found"])),
			int(num(r["added"])), int(num(r["skipped"])), str(r["errors"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

func (m *migrator) peek() (int, error) {
	rows, err := m.rows(`SELECT * FROM torrent_peek_cache`)
	if err != nil {
		return 0, err
	}
	for _, r := range rows {
		if err := m.exec(`INSERT INTO torrent_peek_cache (magnet, peek, created_at) VALUES ($1,$2::jsonb,$3)
			ON CONFLICT (magnet) DO NOTHING`,
			str(r["magnet"]), jsonOr(str(r["peek_json"]), "[]"), ts(r["created_at"])); err != nil {
			return 0, err
		}
	}
	return len(rows), nil
}

// jsonOr — сырой JSON или подстановка, если он битый.
func jsonOr(raw, def string) string {
	raw = strings.TrimSpace(raw)
	if raw != "" && json.Valid([]byte(raw)) {
		return raw
	}
	return def
}

func nullable(v any) any {
	s := str(v)
	if strings.TrimSpace(s) == "" {
		return nil
	}
	return s
}

// ts приводит дату из SQLite (ISO-строка) к time.Time.
func ts(v any) any {
	s := str(v)
	if s == "" {
		return nil
	}
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339, "2006-01-02T15:04:05", "2006-01-02 15:04:05"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t
		}
	}
	return time.Now()
}

func copyPosters(src, dst string) (int, error) {
	if err := os.MkdirAll(dst, 0o755); err != nil {
		return 0, err
	}
	entries, err := os.ReadDir(src)
	if err != nil {
		return 0, err
	}
	n := 0
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		raw, err := os.ReadFile(filepath.Join(src, e.Name()))
		if err != nil {
			continue
		}
		if err := os.WriteFile(filepath.Join(dst, e.Name()), raw, 0o644); err != nil {
			return n, err
		}
		n++
	}
	return n, nil
}
