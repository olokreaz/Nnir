// Package db — модели доменных сущностей и SQL-операции data-сервиса.
package db

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

var ErrNotFound = errors.New("не найдено")

type Store struct {
	Pool *pgxpool.Pool
	// Mirror — база nnir_media: сюда дублируются задачи и фоновые работы.
	// nil, если зеркало выключено (NNIR_MEDIA_DB_URL не задан).
	Mirror *MediaStore
}

func NewStore(pool *pgxpool.Pool) *Store { return &Store{Pool: pool} }

// ------------------------------- Пользователи ------------------------------ //

type User struct {
	ID           string    `db:"id" json:"id"`
	Name         string    `db:"name" json:"name"`
	Email        string    `db:"email" json:"email"`
	PasswordHash string    `db:"password_hash" json:"-"`
	AvatarColor  string    `db:"avatar_color" json:"avatarColor"`
	IsAdmin      bool      `db:"is_admin" json:"isAdmin"`
	Banned       bool      `db:"banned" json:"banned"`
	CreatedAt    time.Time `db:"created_at" json:"-"`
}

func (s *Store) CountUsers(ctx context.Context) (int, error) {
	var n int
	err := s.Pool.QueryRow(ctx, `SELECT COUNT(*) FROM users`).Scan(&n)
	return n, err
}

func (s *Store) CreateUser(ctx context.Context, u *User) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO users (id, name, email, password_hash, avatar_color, is_admin, created_at)
		VALUES ($1,$2,$3,$4,$5,$6,now())`,
		u.ID, u.Name, u.Email, u.PasswordHash, u.AvatarColor, u.IsAdmin)
	return err
}

func (s *Store) UserByEmail(ctx context.Context, email string) (*User, error) {
	return s.scanUser(s.Pool.QueryRow(ctx, `
		SELECT id, name, email, password_hash, avatar_color, is_admin, banned, created_at
		FROM users WHERE email = $1`, email))
}

func (s *Store) UserByID(ctx context.Context, id string) (*User, error) {
	return s.scanUser(s.Pool.QueryRow(ctx, `
		SELECT id, name, email, password_hash, avatar_color, is_admin, banned, created_at
		FROM users WHERE id = $1`, id))
}

func (s *Store) scanUser(row pgx.Row) (*User, error) {
	var u User
	err := row.Scan(&u.ID, &u.Name, &u.Email, &u.PasswordHash, &u.AvatarColor, &u.IsAdmin, &u.Banned, &u.CreatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &u, nil
}

func (s *Store) CreateSession(ctx context.Context, token, userID string) error {
	_, err := s.Pool.Exec(ctx, `INSERT INTO sessions (token, user_id, created_at) VALUES ($1,$2,now())`, token, userID)
	return err
}

// UserBySession ищет пользователя по непрозрачному токену сессии.
func (s *Store) UserBySession(ctx context.Context, token string) (*User, error) {
	return s.scanUser(s.Pool.QueryRow(ctx, `
		SELECT u.id, u.name, u.email, u.password_hash, u.avatar_color, u.is_admin, u.banned, u.created_at
		FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = $1`, token))
}

func (s *Store) DeleteSession(ctx context.Context, token string) error {
	_, err := s.Pool.Exec(ctx, `DELETE FROM sessions WHERE token = $1`, token)
	return err
}

func (s *Store) SetAdmin(ctx context.Context, userID string) error {
	_, err := s.Pool.Exec(ctx, `UPDATE users SET is_admin = TRUE WHERE id = $1`, userID)
	return err
}

// AdminUser — строка списка пользователей в админке: кто, когда завёлся,
// сколько заказов и когда последний раз что-то делал.
type AdminUser struct {
	ID        string     `json:"id"`
	Name      string     `json:"name"`
	Email     string     `json:"email"`
	IsAdmin   bool       `json:"isAdmin"`
	Banned    bool       `json:"banned"`
	CreatedAt time.Time  `json:"createdAt"`
	Orders    int        `json:"orders"`
	LastSeen  *time.Time `json:"lastSeen,omitempty"`
}

// ListUsers ищет пользователей по имени/email с необязательными фильтрами.
func (s *Store) ListUsers(ctx context.Context, q string, onlyAdmins, onlyOrdered bool) ([]AdminUser, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT u.id, u.name, u.email, u.is_admin, u.banned, u.created_at,
		       (SELECT COUNT(*) FROM orders o WHERE o.user_id = u.id) AS orders,
		       (SELECT MAX(a.created_at) FROM activity a WHERE a.user_id = u.id) AS last_seen
		FROM users u
		WHERE ($1 = '' OR u.name ILIKE '%' || $1 || '%' OR u.email ILIKE '%' || $1 || '%')
		  AND (NOT $2 OR u.is_admin)
		  AND (NOT $3 OR EXISTS (SELECT 1 FROM orders o WHERE o.user_id = u.id))
		ORDER BY u.created_at DESC
		LIMIT 500`, q, onlyAdmins, onlyOrdered)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []AdminUser{}
	for rows.Next() {
		var u AdminUser
		if err := rows.Scan(&u.ID, &u.Name, &u.Email, &u.IsAdmin, &u.Banned, &u.CreatedAt, &u.Orders, &u.LastSeen); err != nil {
			return nil, err
		}
		out = append(out, u)
	}
	return out, rows.Err()
}

// SetUserFlags меняет флаги пользователя; nil-указатель = «не трогать».
func (s *Store) SetUserFlags(ctx context.Context, id string, isAdmin, banned *bool) (*User, error) {
	tag, err := s.Pool.Exec(ctx, `
		UPDATE users SET is_admin = COALESCE($2, is_admin), banned = COALESCE($3, banned)
		WHERE id = $1`, id, isAdmin, banned)
	if err != nil {
		return nil, err
	}
	if tag.RowsAffected() == 0 {
		return nil, ErrNotFound
	}
	return s.UserByID(ctx, id)
}

// DeleteSessionsForUser разлогинивает пользователя во всех сессиях (бан).
func (s *Store) DeleteSessionsForUser(ctx context.Context, userID string) error {
	_, err := s.Pool.Exec(ctx, `DELETE FROM sessions WHERE user_id = $1`, userID)
	return err
}

// Stats — счётчики для дашборда админки. Собираются одним запросом:
// подзапросы дешёвые (индексы по статусам), а панель открывают часто.
type Stats struct {
	Users       int   `json:"users"`
	Admins      int   `json:"admins"`
	Banned      int   `json:"banned"`
	Titles      int   `json:"titles"`
	Orders      int   `json:"orders"`
	Active      int   `json:"active"`
	Pending     int   `json:"pending"`
	Ready       int   `json:"ready"`
	Errors      int   `json:"errors"`
	Rejected    int   `json:"rejected"`
	MainBytes   int64 `json:"mainBytes"`  // SUM(file_size): только основной файл заказа
	FilesBytes  int64 `json:"filesBytes"` // SUM по files: все серии из метаданных
	Bytes       int64 `json:"bytes"`      // реальный объём папок (считает API)
	JobsQueued  int   `json:"jobsQueued"`
	JobsRunning int   `json:"jobsRunning"`
	JobsError   int   `json:"jobsErrors"`
}

func (s *Store) Stats(ctx context.Context) (*Stats, error) {
	var st Stats
	err := s.Pool.QueryRow(ctx, `
		SELECT
		  (SELECT COUNT(*) FROM users),
		  (SELECT COUNT(*) FROM users WHERE is_admin),
		  (SELECT COUNT(*) FROM users WHERE banned),
		  (SELECT COUNT(*) FROM titles),
		  (SELECT COUNT(*) FROM orders),
		  (SELECT COUNT(*) FROM orders WHERE status IN ('queued','downloading')),
		  (SELECT COUNT(*) FROM orders WHERE status = 'pending_approval'),
		  (SELECT COUNT(*) FROM orders WHERE status = 'ready'),
		  (SELECT COUNT(*) FROM orders WHERE status = 'error'),
		  (SELECT COUNT(*) FROM orders WHERE status = 'rejected'),
		  (SELECT COALESCE(SUM(file_size), 0) FROM orders WHERE status = 'ready'),
		  (SELECT COALESCE(SUM((f->>'size')::bigint), 0) FROM orders, jsonb_array_elements(orders.files) f
		     WHERE orders.status = 'ready'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status = 'queued'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status = 'running'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status = 'error')
	`).Scan(&st.Users, &st.Admins, &st.Banned, &st.Titles, &st.Orders, &st.Active,
		&st.Pending, &st.Ready, &st.Errors, &st.Rejected, &st.MainBytes, &st.FilesBytes,
		&st.JobsQueued, &st.JobsRunning, &st.JobsError)
	if err != nil {
		return nil, err
	}
	return &st, nil
}

// OrderDirs — пути файлов заказов: по ним считается реальный объём на диске.
func (s *Store) OrderDirs(ctx context.Context) ([]string, error) {
	rows, err := s.Pool.Query(ctx, `SELECT DISTINCT file_path FROM orders WHERE file_path <> ''`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []string
	for rows.Next() {
		var p string
		if err := rows.Scan(&p); err != nil {
			return nil, err
		}
		out = append(out, p)
	}
	return out, rows.Err()
}

// CountTitles — сколько тайтлов в каталоге (для дашборда админки).
func (s *Store) CountTitles(ctx context.Context) (int, error) {
	var n int
	err := s.Pool.QueryRow(ctx, `SELECT COUNT(*) FROM titles`).Scan(&n)
	return n, err
}

// --------------------------------- Каталог --------------------------------- //

type Title struct {
	ID           string     `db:"id" json:"id"`
	Title        string     `db:"title" json:"title"`
	Year         int        `db:"year" json:"year"`
	Genre        string     `db:"genre" json:"genre"`
	Rating       float64    `db:"rating" json:"rating"`
	Category     string     `db:"category" json:"category"`
	Description  string     `db:"description" json:"description"`
	Poster       string     `db:"poster" json:"poster"`
	Backdrop     string     `db:"backdrop" json:"-"`
	Duration     *int       `db:"duration" json:"-"`
	Seasons      *int       `db:"seasons" json:"-"`
	AddedAt      time.Time  `db:"added_at" json:"addedAt"`
	Cast         []byte     `db:"cast" json:"cast"`
	Tags         []byte     `db:"tags" json:"tags"`
	Awards       []byte     `db:"awards" json:"awards"`
	Stills       []byte     `db:"stills" json:"stills"`
	AISummary    *string    `db:"ai_summary" json:"aiSummary"`
	Featured     bool       `db:"featured" json:"featured"`
	IMDbID       string     `db:"imdb_id" json:"-"`
	TMDBID       string     `db:"tmdb_id" json:"-"`
	KPID         string     `db:"kp_id" json:"-"`
	ShikimoriID  string     `db:"shikimori_id" json:"-"`
	OMDB         []byte     `db:"omdb" json:"-"`
	OMDBFetched  *time.Time `db:"omdb_fetched_at" json:"-"`
	OMDBError    string     `db:"omdb_error" json:"-"`
	LookupIMDbID string     `db:"lookup_imdb_id" json:"-"`
	LookupSource string     `db:"lookup_source" json:"-"`
	Likes        int64      `db:"likes" json:"likes"`
}

const titleColumns = `t.id, t.title, t.year, t.genre, t.rating, t.category, t.description, t.poster,
	t.backdrop, t.duration, t.seasons, t.added_at, t.cast_list, t.tags, t.awards, t.stills, t.ai_summary,
	t.featured, t.imdb_id, t.tmdb_id, t.kp_id, t.shikimori_id, t.omdb, t.omdb_fetched_at, t.omdb_error,
	t.lookup_imdb_id, t.lookup_source, COALESCE(f.cnt, 0) AS likes`

const titleFrom = ` FROM titles t
	LEFT JOIN (SELECT title_id, COUNT(*) AS cnt FROM favorites GROUP BY title_id) f ON f.title_id = t.id`

func scanTitles(rows pgx.Rows) ([]Title, error) {
	defer rows.Close()
	out := make([]Title, 0, 64)
	for rows.Next() {
		var t Title
		if err := rows.Scan(&t.ID, &t.Title, &t.Year, &t.Genre, &t.Rating, &t.Category, &t.Description,
			&t.Poster, &t.Backdrop, &t.Duration, &t.Seasons, &t.AddedAt, &t.Cast, &t.Tags, &t.Awards,
			&t.Stills, &t.AISummary, &t.Featured, &t.IMDbID, &t.TMDBID, &t.KPID, &t.ShikimoriID,
			&t.OMDB, &t.OMDBFetched, &t.OMDBError, &t.LookupIMDbID, &t.LookupSource, &t.Likes); err != nil {
			return nil, err
		}
		out = append(out, t)
	}
	return out, rows.Err()
}

func (s *Store) ListTitles(ctx context.Context) ([]Title, error) {
	rows, err := s.Pool.Query(ctx, `SELECT `+titleColumns+titleFrom+` ORDER BY lower(t.title)`)
	if err != nil {
		return nil, err
	}
	return scanTitles(rows)
}

func (s *Store) TitleByID(ctx context.Context, id string) (*Title, error) {
	rows, err := s.Pool.Query(ctx, `SELECT `+titleColumns+titleFrom+` WHERE t.id = $1`, id)
	if err != nil {
		return nil, err
	}
	list, err := scanTitles(rows)
	if err != nil {
		return nil, err
	}
	if len(list) == 0 {
		return nil, ErrNotFound
	}
	return &list[0], nil
}

func (s *Store) TitlesByIDs(ctx context.Context, ids []string) ([]Title, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	rows, err := s.Pool.Query(ctx, `SELECT `+titleColumns+titleFrom+` WHERE t.id = ANY($1)`, ids)
	if err != nil {
		return nil, err
	}
	return scanTitles(rows)
}

func (s *Store) TitleExists(ctx context.Context, id string) (bool, error) {
	var ok bool
	err := s.Pool.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM titles WHERE id = $1)`, id).Scan(&ok)
	return ok, err
}

// TitleInput — то, что «мозг» присылает при наполнении/обогащении каталога.
// nil-поля при PATCH не трогаются (COALESCE), при INSERT берут значения по умолчанию.
type TitleInput struct {
	ID           string     `json:"id"`
	Title        *string    `json:"title"`
	Year         *int       `json:"year"`
	Genre        *string    `json:"genre"`
	Rating       *float64   `json:"rating"`
	Category     *string    `json:"category"`
	Description  *string    `json:"description"`
	Poster       *string    `json:"poster"`
	Backdrop     *string    `json:"backdrop"`
	Duration     *int       `json:"duration"`
	Seasons      *int       `json:"seasons"`
	Cast         []string   `json:"cast"`
	Tags         []string   `json:"tags"`
	Awards       []string   `json:"awards"`
	Stills       []string   `json:"stills"`
	AISummary    *string    `json:"aiSummary"`
	Featured     *bool      `json:"featured"`
	IMDbID       *string    `json:"imdbId"`
	TMDBID       *string    `json:"tmdbId"`
	KPID         *string    `json:"kpId"`
	ShikimoriID  *string    `json:"shikimoriId"`
	OMDB         []byte     `json:"-"`
	OMDBRaw      *string    `json:"omdb"` // сырой JSON ответа OMDB
	OMDBError    *string    `json:"omdbError"`
	LookupIMDbID *string    `json:"lookupImdbId"`
	LookupSource *string    `json:"lookupSource"`
	AddedAt      *time.Time `json:"addedAt"`
}

func (s *Store) UpsertTitles(ctx context.Context, in []TitleInput) error {
	if len(in) == 0 {
		return nil
	}
	batch := &pgx.Batch{}
	for _, t := range in {
		omdb := t.OMDB
		if len(omdb) == 0 && t.OMDBRaw != nil && *t.OMDBRaw != "" {
			omdb = []byte(*t.OMDBRaw)
		}
		var omdbArg any
		if len(omdb) > 0 {
			omdbArg = jsonArg(omdb)
		}
		batch.Queue(`
			INSERT INTO titles (id, title, year, genre, rating, category, description, poster, backdrop,
				duration, seasons, cast_list, tags, awards, stills, ai_summary, featured,
				imdb_id, tmdb_id, kp_id, shikimori_id, omdb, omdb_fetched_at, omdb_error,
				lookup_imdb_id, lookup_source, added_at)
			VALUES ($1::text, COALESCE($2::text,''), COALESCE($3::int,0), COALESCE($4::text,''),
				COALESCE($5::double precision,0), COALESCE($6::text,''),
				COALESCE($7::text,''), COALESCE($8::text,''), COALESCE($9::text,''),
				$10::int, $11::int,
				COALESCE($12::jsonb,'[]'::jsonb), COALESCE($13::jsonb,'[]'::jsonb),
				COALESCE($14::jsonb,'[]'::jsonb), COALESCE($15::jsonb,'[]'::jsonb),
				$16::text, COALESCE($17::bool,false),
				COALESCE($18::text,''), COALESCE($19::text,''), COALESCE($20::text,''), COALESCE($21::text,''),
				$22::jsonb, CASE WHEN $22::jsonb IS NULL THEN NULL ELSE now() END, COALESCE($23::text,''),
				COALESCE($24::text,''), COALESCE($25::text,''), COALESCE($26::timestamptz, now()))
			ON CONFLICT (id) DO UPDATE SET
				title       = CASE WHEN $2::text IS NULL THEN titles.title ELSE $2 END,
				year        = COALESCE($3, titles.year),
				genre       = CASE WHEN $4::text IS NULL THEN titles.genre ELSE $4 END,
				rating      = COALESCE($5, titles.rating),
				category    = CASE WHEN $6::text IS NULL THEN titles.category ELSE $6 END,
				description = CASE WHEN $7::text IS NULL THEN titles.description ELSE $7 END,
				poster      = CASE WHEN $8::text IS NULL THEN titles.poster ELSE $8 END,
				backdrop    = CASE WHEN $9::text IS NULL THEN titles.backdrop ELSE $9 END,
				duration    = COALESCE($10, titles.duration),
				seasons     = COALESCE($11, titles.seasons),
				cast_list   = CASE WHEN $12::jsonb IS NULL THEN titles.cast_list ELSE $12::jsonb END,
				tags        = CASE WHEN $13::jsonb IS NULL THEN titles.tags ELSE $13::jsonb END,
				awards      = CASE WHEN $14::jsonb IS NULL THEN titles.awards ELSE $14::jsonb END,
				stills      = CASE WHEN $15::jsonb IS NULL THEN titles.stills ELSE $15::jsonb END,
				ai_summary  = COALESCE($16, titles.ai_summary),
				featured    = COALESCE($17, titles.featured),
				imdb_id     = CASE WHEN $18::text IS NULL THEN titles.imdb_id ELSE $18 END,
				tmdb_id     = CASE WHEN $19::text IS NULL THEN titles.tmdb_id ELSE $19 END,
				kp_id       = CASE WHEN $20::text IS NULL THEN titles.kp_id ELSE $20 END,
				shikimori_id= CASE WHEN $21::text IS NULL THEN titles.shikimori_id ELSE $21 END,
				omdb        = CASE WHEN $22::jsonb IS NULL THEN titles.omdb ELSE $22::jsonb END,
				omdb_fetched_at = CASE WHEN $22::jsonb IS NULL THEN titles.omdb_fetched_at ELSE now() END,
				omdb_error  = COALESCE($23, titles.omdb_error),
				lookup_imdb_id = CASE WHEN $24::text IS NULL THEN titles.lookup_imdb_id ELSE $24 END,
				lookup_source  = CASE WHEN $25::text IS NULL THEN titles.lookup_source ELSE $25 END`,
			t.ID, t.Title, t.Year, t.Genre, t.Rating, t.Category, t.Description, t.Poster, t.Backdrop,
			t.Duration, t.Seasons, jsonList(t.Cast), jsonList(t.Tags), jsonList(t.Awards), jsonList(t.Stills),
			t.AISummary, t.Featured, t.IMDbID, t.TMDBID, t.KPID, t.ShikimoriID, omdbArg, t.OMDBError,
			t.LookupIMDbID, t.LookupSource, t.AddedAt)
	}
	return s.Pool.SendBatch(ctx, batch).Close()
}

// jsonArg превращает сырой JSON в параметр jsonb: передаём текстом, Postgres
// сам кастует его по явному $N::jsonb в запросе ([]byte уехал бы как bytea).
func jsonArg(raw []byte) any { return string(raw) }

// jsonList — срез строк в jsonb (nil → SQL NULL, чтобы PATCH не затирал поле).
func jsonList(v []string) any {
	if v == nil {
		return nil
	}
	b, err := json.Marshal(v)
	if err != nil {
		return nil
	}
	return string(b)
}

func (s *Store) DeleteTitle(ctx context.Context, id string) error {
	_, err := s.Pool.Exec(ctx, `DELETE FROM titles WHERE id = $1`, id)
	return err
}

// ---------------------------- Внешние тайтлы ------------------------------- //

type ExternalTitle struct {
	IMDbID      string    `db:"imdb_id" json:"imdbId"`
	OMDB        []byte    `db:"omdb" json:"omdb"`
	PosterLocal string    `db:"poster_local" json:"posterLocal"`
	FetchedAt   time.Time `db:"fetched_at" json:"fetchedAt"`
	SourceQuery string    `db:"source_query" json:"sourceQuery"`
}

func (s *Store) PutExternalTitle(ctx context.Context, e *ExternalTitle) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO external_titles (imdb_id, omdb, poster_local, fetched_at, source_query)
		VALUES ($1, $2, $3, COALESCE($4, now()), COALESCE($5, ''))
		ON CONFLICT (imdb_id) DO UPDATE SET
			omdb = EXCLUDED.omdb,
			poster_local = CASE WHEN EXCLUDED.poster_local = '' THEN external_titles.poster_local ELSE EXCLUDED.poster_local END,
			fetched_at = EXCLUDED.fetched_at,
			source_query = EXCLUDED.source_query`,
		e.IMDbID, jsonArg(e.OMDB), e.PosterLocal, e.FetchedAt, e.SourceQuery)
	return err
}

func (s *Store) ExternalTitleByID(ctx context.Context, imdbID string) (*ExternalTitle, error) {
	var e ExternalTitle
	err := s.Pool.QueryRow(ctx, `
		SELECT imdb_id, omdb, poster_local, fetched_at, source_query FROM external_titles WHERE imdb_id = $1`,
		imdbID).Scan(&e.IMDbID, &e.OMDB, &e.PosterLocal, &e.FetchedAt, &e.SourceQuery)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &e, nil
}

func (s *Store) ListExternalTitles(ctx context.Context) ([]ExternalTitle, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT imdb_id, omdb, poster_local, fetched_at, source_query FROM external_titles`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []ExternalTitle
	for rows.Next() {
		var e ExternalTitle
		if err := rows.Scan(&e.IMDbID, &e.OMDB, &e.PosterLocal, &e.FetchedAt, &e.SourceQuery); err != nil {
			return nil, err
		}
		out = append(out, e)
	}
	return out, rows.Err()
}

// ------------------------- Избранное / комментарии ------------------------- //

func (s *Store) FavoriteIDs(ctx context.Context, userID string) ([]string, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT title_id FROM favorites WHERE user_id = $1 ORDER BY created_at DESC`, userID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []string{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		out = append(out, id)
	}
	return out, rows.Err()
}

// ToggleFavorite переключает лайк в одной транзакции и возвращает новое
// состояние и общее число лайков тайтла.
func (s *Store) ToggleFavorite(ctx context.Context, userID, titleID string) (liked bool, likes int64, err error) {
	err = Tx(ctx, s.Pool, func(tx pgx.Tx) error {
		var exists bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM favorites WHERE user_id=$1 AND title_id=$2)`,
			userID, titleID).Scan(&exists); err != nil {
			return err
		}
		if exists {
			if _, err := tx.Exec(ctx, `DELETE FROM favorites WHERE user_id=$1 AND title_id=$2`, userID, titleID); err != nil {
				return err
			}
		} else {
			if _, err := tx.Exec(ctx,
				`INSERT INTO favorites (user_id, title_id, created_at) VALUES ($1,$2,now())`,
				userID, titleID); err != nil {
				return err
			}
		}
		liked = !exists
		return tx.QueryRow(ctx, `SELECT COUNT(*) FROM favorites WHERE title_id=$1`, titleID).Scan(&likes)
	})
	return liked, likes, err
}

type Comment struct {
	ID          string    `db:"id" json:"id"`
	TitleID     string    `db:"title_id" json:"titleId"`
	AuthorID    string    `db:"author_id" json:"authorId"`
	AuthorName  string    `db:"author_name" json:"authorName"`
	AuthorColor string    `db:"author_color" json:"authorColor"`
	Text        string    `db:"text" json:"text"`
	CreatedAt   time.Time `db:"created_at" json:"createdAt"`
	Likes       int       `db:"likes" json:"likes"`
}

func (s *Store) ListComments(ctx context.Context, titleID string) ([]Comment, error) {
	q := `SELECT id, title_id, author_id, author_name, author_color, text, created_at, likes FROM comments`
	args := []any{}
	if titleID != "" {
		q += ` WHERE title_id = $1`
		args = append(args, titleID)
	}
	q += ` ORDER BY created_at DESC`
	rows, err := s.Pool.Query(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Comment{}
	for rows.Next() {
		var c Comment
		if err := rows.Scan(&c.ID, &c.TitleID, &c.AuthorID, &c.AuthorName, &c.AuthorColor,
			&c.Text, &c.CreatedAt, &c.Likes); err != nil {
			return nil, err
		}
		out = append(out, c)
	}
	return out, rows.Err()
}

func (s *Store) AddComment(ctx context.Context, c *Comment) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO comments (id, title_id, author_id, author_name, author_color, text, created_at, likes)
		VALUES ($1,$2,$3,$4,$5,$6,now(),0)`,
		c.ID, c.TitleID, c.AuthorID, c.AuthorName, c.AuthorColor, c.Text)
	return err
}

// ------------------------- Прогресс просмотра ----------------------------- //

type Watch struct {
	TitleID   string    `db:"title_id" json:"titleId"`
	Progress  int       `db:"progress" json:"progress"`
	Episode   int       `db:"episode" json:"episode"`
	Position  int       `db:"position" json:"position"`
	Duration  int       `db:"duration" json:"duration"`
	UpdatedAt time.Time `db:"updated_at" json:"updatedAt"`
}

func (s *Store) ListWatch(ctx context.Context, userID string) ([]Watch, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT title_id, progress, episode, position, duration, updated_at
		FROM watch_progress WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 8`, userID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Watch{}
	for rows.Next() {
		var w Watch
		if err := rows.Scan(&w.TitleID, &w.Progress, &w.Episode, &w.Position, &w.Duration, &w.UpdatedAt); err != nil {
			return nil, err
		}
		out = append(out, w)
	}
	return out, rows.Err()
}

func (s *Store) UpsertWatch(ctx context.Context, userID string, w Watch) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO watch_progress (user_id, title_id, progress, episode, position, duration, updated_at)
		VALUES ($1,$2,$3,$4,$5,$6,now())
		ON CONFLICT (user_id, title_id) DO UPDATE SET
			progress = EXCLUDED.progress, episode = EXCLUDED.episode,
			position = EXCLUDED.position, duration = EXCLUDED.duration, updated_at = now()`,
		userID, w.TitleID, w.Progress, w.Episode, w.Position, w.Duration)
	return err
}

// ------------------------------- Активность -------------------------------- //

type Activity struct {
	Type      string    `db:"type" json:"type"`
	TitleID   string    `db:"title_id" json:"titleId"`
	Detail    string    `db:"detail" json:"detail"`
	CreatedAt time.Time `db:"created_at" json:"createdAt"`
}

func (s *Store) LogActivity(ctx context.Context, userID, kind, titleID, detail string) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO activity (user_id, type, title_id, detail, created_at) VALUES ($1,$2,$3,$4,now())`,
		userID, kind, titleID, detail)
	return err
}

func (s *Store) ListActivity(ctx context.Context, userID string, limit int) ([]Activity, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT type, title_id, detail, created_at FROM activity
		WHERE user_id = $1 ORDER BY created_at DESC, id DESC LIMIT $2`, userID, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Activity{}
	for rows.Next() {
		var a Activity
		if err := rows.Scan(&a.Type, &a.TitleID, &a.Detail, &a.CreatedAt); err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}

// --------------------------------- Заказы ---------------------------------- //

const OrderStatuses = "queued|downloading|ready|error|pending_approval|rejected"

type Order struct {
	ID           string    `db:"id" json:"id"`
	UserID       string    `db:"user_id" json:"userId"`
	UserName     string    `db:"user_name" json:"userName"`
	UserEmail    string    `db:"user_email" json:"userEmail"`
	TitleID      string    `db:"title_id" json:"titleId"`
	Title        string    `db:"title" json:"title"`
	Episode      int       `db:"episode" json:"episode"`
	Source       string    `db:"source" json:"source"`
	Magnet       string    `db:"magnet" json:"magnet"`
	Status       string    `db:"status" json:"status"`
	Progress     float64   `db:"progress" json:"progress"`
	FilePath     string    `db:"file_path" json:"filePath"`
	FileSize     int64     `db:"file_size" json:"fileSize"`
	Preview      string    `db:"preview" json:"preview"`
	Error        string    `db:"error" json:"error"`
	CreatedAt    time.Time `db:"created_at" json:"createdAt"`
	UpdatedAt    time.Time `db:"updated_at" json:"updatedAt"`
	Alternatives []byte    `db:"alternatives" json:"alternatives"`
	TorrentSize  int64     `db:"torrent_size" json:"torrentSize"`
	Files        []byte    `db:"files" json:"files"`
	MediaInfo    []byte    `db:"media_info" json:"mediaInfo"`
}

const orderColumns = `o.id, o.user_id, COALESCE(u.name,'') AS user_name, COALESCE(u.email,'') AS user_email,
	o.title_id, o.title, o.episode, o.source, o.magnet, o.status, o.progress, o.file_path, o.file_size,
	o.preview, o.error, o.created_at, o.updated_at, o.alternatives, o.torrent_size, o.files, o.media_info`

const orderFrom = ` FROM orders o LEFT JOIN users u ON u.id = o.user_id`

func scanOrders(rows pgx.Rows) ([]Order, error) {
	defer rows.Close()
	out := []Order{}
	for rows.Next() {
		var o Order
		if err := rows.Scan(&o.ID, &o.UserID, &o.UserName, &o.UserEmail, &o.TitleID, &o.Title, &o.Episode,
			&o.Source, &o.Magnet, &o.Status, &o.Progress, &o.FilePath, &o.FileSize, &o.Preview, &o.Error,
			&o.CreatedAt, &o.UpdatedAt, &o.Alternatives, &o.TorrentSize, &o.Files, &o.MediaInfo); err != nil {
			return nil, err
		}
		out = append(out, o)
	}
	return out, rows.Err()
}

func (s *Store) OrderByID(ctx context.Context, id string) (*Order, error) {
	rows, err := s.Pool.Query(ctx, `SELECT `+orderColumns+orderFrom+` WHERE o.id = $1`, id)
	if err != nil {
		return nil, err
	}
	list, err := scanOrders(rows)
	if err != nil {
		return nil, err
	}
	if len(list) == 0 {
		return nil, ErrNotFound
	}
	return &list[0], nil
}

func (s *Store) OrdersForUser(ctx context.Context, userID string) ([]Order, error) {
	rows, err := s.Pool.Query(ctx, `SELECT `+orderColumns+orderFrom+` WHERE o.user_id = $1 ORDER BY o.created_at DESC`, userID)
	if err != nil {
		return nil, err
	}
	return scanOrders(rows)
}

func (s *Store) AllOrders(ctx context.Context) ([]Order, error) {
	rows, err := s.Pool.Query(ctx, `SELECT `+orderColumns+orderFrom+` ORDER BY o.created_at DESC`)
	if err != nil {
		return nil, err
	}
	return scanOrders(rows)
}

type OrderInput struct {
	ID           string          `json:"id"`
	UserID       string          `json:"userId"`
	TitleID      string          `json:"titleId"`
	Title        string          `json:"title"`
	Episode      int             `json:"episode"`
	Source       string          `json:"source"`
	Magnet       string          `json:"magnet"`
	Status       string          `json:"status"`
	Progress     *float64        `json:"progress"`
	FilePath     *string         `json:"filePath"`
	FileSize     *int64          `json:"fileSize"`
	Preview      *string         `json:"preview"`
	Error        *string         `json:"error"`
	Alternatives json.RawMessage `json:"alternatives"`
	TorrentSize  *int64          `json:"torrentSize"`
	Files        []byte          `json:"-"`
	FilesRaw     *string         `json:"files"`
	MediaInfo    *string         `json:"mediaInfo"`
}

func (s *Store) CreateOrder(ctx context.Context, o *OrderInput) error {
	files := o.Files
	if len(files) == 0 && o.FilesRaw != nil && *o.FilesRaw != "" {
		files = []byte(*o.FilesRaw)
	}
	status := o.Status
	if status == "" {
		status = "queued"
	}
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO orders (id, user_id, title_id, title, episode, source, magnet, status, progress,
			file_path, file_size, preview, error, alternatives, torrent_size, files, created_at, updated_at)
		VALUES ($1::text, $2::text, $3::text, $4::text, $5::int, $6::text, $7::text, $8::text,
			COALESCE($9::double precision,0), COALESCE($10::text,''), COALESCE($11::bigint,0),
			COALESCE($12::text,''), COALESCE($13::text,''), COALESCE($14::jsonb,'[]'::jsonb),
			COALESCE($15::bigint,0), COALESCE($16::jsonb,'[]'::jsonb), now(), now())`,
		o.ID, o.UserID, o.TitleID, o.Title, o.Episode, o.Source, o.Magnet, status, o.Progress,
		o.FilePath, o.FileSize, o.Preview, o.Error, rawOrNil(o.Alternatives), o.TorrentSize, jsonArgOrNil(files))
	if err == nil {
		// Зеркало в nnir_media: пока копия, источник правды — orders.
		_ = s.Mirror.CreateTask(ctx, o)
		s.Mirror.SyncFiles(ctx, o.ID, files)
	}
	return err
}

// rawOrNil — сырой JSON как параметр jsonb; пустое → NULL (не менять поле).
func rawOrNil(b json.RawMessage) any {
	if len(b) == 0 {
		return nil
	}
	return string(b)
}

func jsonArgOrNil(b []byte) any {
	if len(b) == 0 {
		return nil
	}
	return jsonArg(b)
}

// UpdateOrder меняет только переданные поля (nil = не трогать).
func (s *Store) UpdateOrder(ctx context.Context, id string, o *OrderInput) error {
	files := o.Files
	if len(files) == 0 && o.FilesRaw != nil && *o.FilesRaw != "" {
		files = []byte(*o.FilesRaw)
	}
	var media any
	if o.MediaInfo != nil && *o.MediaInfo != "" {
		media = jsonArg([]byte(*o.MediaInfo))
	}
	tag, err := s.Pool.Exec(ctx, `
		UPDATE orders SET
			status      = COALESCE($2, status),
			episode     = COALESCE($3, episode),
			source      = COALESCE($4, source),
			magnet      = COALESCE($5, magnet),
			progress    = COALESCE($6, progress),
			file_path   = COALESCE($7, file_path),
			file_size   = COALESCE($8, file_size),
			preview     = COALESCE($9, preview),
			error       = COALESCE($10, error),
			alternatives= COALESCE($11::jsonb, alternatives),
			torrent_size= COALESCE($12, torrent_size),
			files       = COALESCE($13::jsonb, files),
			media_info  = COALESCE($14::jsonb, media_info),
			-- NULLIF + COALESCE: пустая строка/отсутствие поля = «не менять»
			-- (pgx для nil-указателя может прийти пустым текстом, а не NULL).
			title       = COALESCE(NULLIF($15::text, ''), title),
			title_id    = COALESCE(NULLIF($16::text, ''), title_id),
			updated_at  = now()
		WHERE id = $1`,
		id, strPtr(o.Status), nullableInt(o.Episode), strPtr(o.Source), strPtr(o.Magnet),
		o.Progress, o.FilePath, o.FileSize, o.Preview, o.Error,
		rawOrNil(o.Alternatives), o.TorrentSize, jsonArgOrNil(files), media,
		o.Title, o.TitleID)
	if err != nil {
		return err
	}
	if tag.RowsAffected() == 0 {
		return ErrNotFound
	}
	s.Mirror.PatchTask(ctx, id, o)
	s.Mirror.SyncFiles(ctx, id, files)
	return nil
}

// strPtr — пустая строка в UPDATE значит «не менять» (NULL в COALESCE).
func strPtr(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func nullableInt(v int) any {
	if v == 0 {
		return nil
	}
	return v
}

func (s *Store) DeleteOrder(ctx context.Context, id string) error {
	_, err := s.Pool.Exec(ctx, `DELETE FROM orders WHERE id = $1`, id)
	if err == nil && s.Mirror != nil {
		s.Mirror.DeleteTask(ctx, id)
	}
	return err
}

// OrdersByStatus — то, что забирает воркер скачивания у «мозга».
func (s *Store) OrdersByStatus(ctx context.Context, statuses ...string) ([]Order, error) {
	rows, err := s.Pool.Query(ctx, `SELECT `+orderColumns+orderFrom+` WHERE o.status = ANY($1) ORDER BY o.created_at`, statuses)
	if err != nil {
		return nil, err
	}
	return scanOrders(rows)
}

// -------------------------------- Артефакты -------------------------------- //

type Artifact struct {
	ID        string    `db:"id" json:"id"`
	Kind      string    `db:"kind" json:"kind"`
	Owner     string    `db:"owner" json:"owner"`
	Key       string    `db:"key" json:"key"`
	Path      string    `db:"path" json:"path"`
	Mime      string    `db:"mime" json:"mime"`
	Width     *int      `db:"width" json:"width"`
	Height    *int      `db:"height" json:"height"`
	Bytes     int64     `db:"bytes" json:"bytes"`
	SHA256    string    `db:"sha256" json:"sha256"`
	SourceURL string    `db:"source_url" json:"sourceUrl"`
	CreatedAt time.Time `db:"created_at" json:"createdAt"`
}

func (s *Store) PutArtifact(ctx context.Context, a *Artifact) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO artifacts (id, kind, owner, key, path, mime, width, height, bytes, sha256, source_url, created_at)
		VALUES ($1,$2,$3,$4,$5,COALESCE($6,''),$7,$8,$9,COALESCE($10,''),COALESCE($11,''),now())
		ON CONFLICT (id) DO UPDATE SET
			path = EXCLUDED.path, mime = EXCLUDED.mime, width = EXCLUDED.width, height = EXCLUDED.height,
			bytes = EXCLUDED.bytes, sha256 = EXCLUDED.sha256, source_url = EXCLUDED.source_url`,
		a.ID, a.Kind, a.Owner, a.Key, a.Path, a.Mime, a.Width, a.Height, a.Bytes, a.SHA256, a.SourceURL)
	return err
}

func (s *Store) Artifact(ctx context.Context, kind, owner, key string) (*Artifact, error) {
	var a Artifact
	err := s.Pool.QueryRow(ctx, `
		SELECT id, kind, owner, key, path, mime, width, height, bytes, sha256, source_url, created_at
		FROM artifacts WHERE kind=$1 AND owner=$2 AND key=$3`, kind, owner, key).
		Scan(&a.ID, &a.Kind, &a.Owner, &a.Key, &a.Path, &a.Mime, &a.Width, &a.Height, &a.Bytes,
			&a.SHA256, &a.SourceURL, &a.CreatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &a, nil
}

func (s *Store) ArtifactBySHA(ctx context.Context, sha string) (*Artifact, error) {
	var a Artifact
	err := s.Pool.QueryRow(ctx, `
		SELECT id, kind, owner, key, path, mime, width, height, bytes, sha256, source_url, created_at
		FROM artifacts WHERE sha256=$1 LIMIT 1`, sha).
		Scan(&a.ID, &a.Kind, &a.Owner, &a.Key, &a.Path, &a.Mime, &a.Width, &a.Height, &a.Bytes,
			&a.SHA256, &a.SourceURL, &a.CreatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &a, nil
}

func (s *Store) ArtifactsByOwner(ctx context.Context, owner string) ([]Artifact, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT id, kind, owner, key, path, mime, width, height, bytes, sha256, source_url, created_at
		FROM artifacts WHERE owner=$1 ORDER BY created_at`, owner)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Artifact{}
	for rows.Next() {
		var a Artifact
		if err := rows.Scan(&a.ID, &a.Kind, &a.Owner, &a.Key, &a.Path, &a.Mime, &a.Width, &a.Height,
			&a.Bytes, &a.SHA256, &a.SourceURL, &a.CreatedAt); err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}

// ---------------------------- Задания на медиа ----------------------------- //

type Job struct {
	ID       int64  `db:"id"`
	Kind     string `db:"kind"`
	OrderID  string `db:"order_id"`
	File     string `db:"file"`
	Episode  int    `db:"episode"`
	Attempts int    `db:"attempts"`
}

func (s *Store) EnqueueJob(ctx context.Context, kind, orderID, file string, episode int) error {
	// Ключ дедупликации — (kind, order, серия), а не путь: после remux mkv→mp4
	// имя файла меняется, и раньше на один и тот же эпизод появлялись две задачи
	// (одна падала на удалённом .mkv).
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO media_jobs (kind, order_id, file, episode, status, created_at)
		SELECT $1,$2,$3,$4,'queued',now()
		WHERE NOT EXISTS (
			SELECT 1 FROM media_jobs
			WHERE kind = $1 AND order_id = $2 AND episode = $4
		)`,
		kind, orderID, file, episode)
	if err == nil {
		s.Mirror.EnqueueJob(ctx, kind, orderID, file, episode)
	}
	return err
}

// ClaimJob берёт одну задачу из очереди (SKIP LOCKED — воркеры не дерутся).
func (s *Store) ClaimJob(ctx context.Context) (*Job, error) {
	var j Job
	err := s.Pool.QueryRow(ctx, `
		UPDATE media_jobs SET status='running', started_at=now(), attempts=attempts+1
		WHERE id = (
			SELECT id FROM media_jobs WHERE status='queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
		)
		RETURNING id, kind, order_id, file, episode, attempts`).
		Scan(&j.ID, &j.Kind, &j.OrderID, &j.File, &j.Episode, &j.Attempts)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &j, nil
}

func (s *Store) FinishJob(ctx context.Context, id int64, jobErr string) error {
	status := "done"
	if jobErr != "" {
		status = "error"
	}
	_, err := s.Pool.Exec(ctx, `
		UPDATE media_jobs SET status=$2, error=$3, finished_at=now() WHERE id=$1`, id, status, jobErr)
	return err
}

// --------------------------------- Журнал ---------------------------------- //

func (s *Store) PutSeen(ctx context.Context, source, sourceID, titleID, status, query string) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO discover_seen (source, source_id, title_id, status, query, created_at)
		VALUES ($1,$2,$3,$4,$5,now())
		ON CONFLICT (source, source_id) DO NOTHING`, source, sourceID, titleID, status, query)
	return err
}

func (s *Store) SeenIDs(ctx context.Context, source string) (map[string]string, error) {
	rows, err := s.Pool.Query(ctx, `SELECT source_id, status FROM discover_seen WHERE source=$1`, source)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]string{}
	for rows.Next() {
		var id, st string
		if err := rows.Scan(&id, &st); err != nil {
			return nil, err
		}
		out[id] = st
	}
	return out, rows.Err()
}

func (s *Store) SeenStats(ctx context.Context) (map[string]map[string]int, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT source, status, COUNT(*) FROM discover_seen GROUP BY source, status`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]map[string]int{}
	for rows.Next() {
		var source, status string
		var n int
		if err := rows.Scan(&source, &status, &n); err != nil {
			return nil, err
		}
		if out[source] == nil {
			out[source] = map[string]int{}
		}
		out[source][status] = n
	}
	return out, rows.Err()
}

type DiscoverRun struct {
	ID         int64      `db:"id" json:"id"`
	StartedAt  time.Time  `db:"started_at" json:"startedAt"`
	FinishedAt *time.Time `db:"finished_at" json:"finishedAt"`
	Queries    int        `db:"queries" json:"queries"`
	Found      int        `db:"found" json:"found"`
	Added      int        `db:"added" json:"added"`
	Skipped    int        `db:"skipped" json:"skipped"`
	Errors     string     `db:"errors" json:"errors"`
}

func (s *Store) StartRun(ctx context.Context) (int64, error) {
	var id int64
	err := s.Pool.QueryRow(ctx, `INSERT INTO discover_runs (started_at) VALUES (now()) RETURNING id`).Scan(&id)
	return id, err
}

func (s *Store) UpdateRun(ctx context.Context, id int64, queries, found, added, skipped int, errors, finished string) error {
	var fin any
	if finished != "" {
		fin = finished
	}
	_, err := s.Pool.Exec(ctx, `
		UPDATE discover_runs SET queries=$2, found=$3, added=$4, skipped=$5, errors=$6,
			finished_at = COALESCE($7::timestamptz, finished_at) WHERE id=$1`,
		id, queries, found, added, skipped, errors, fin)
	return err
}

func (s *Store) RecentRuns(ctx context.Context, limit int) ([]DiscoverRun, error) {
	rows, err := s.Pool.Query(ctx, `
		SELECT id, started_at, finished_at, queries, found, added, skipped, errors
		FROM discover_runs ORDER BY id DESC LIMIT $1`, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []DiscoverRun{}
	for rows.Next() {
		var r DiscoverRun
		if err := rows.Scan(&r.ID, &r.StartedAt, &r.FinishedAt, &r.Queries, &r.Found, &r.Added,
			&r.Skipped, &r.Errors); err != nil {
			return nil, err
		}
		out = append(out, r)
	}
	return out, rows.Err()
}

// Кеш «заглянуть в торрент» (magnet → список файлов).
func (s *Store) PeekGet(ctx context.Context, magnet string) ([]byte, bool, error) {
	var raw []byte
	err := s.Pool.QueryRow(ctx,
		`SELECT peek FROM torrent_peek_cache WHERE magnet=$1 AND created_at > now() - interval '24 hours'`,
		magnet).Scan(&raw)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	return raw, true, nil
}

func (s *Store) PeekPut(ctx context.Context, magnet string, peek []byte) error {
	_, err := s.Pool.Exec(ctx, `
		INSERT INTO torrent_peek_cache (magnet, peek, created_at) VALUES ($1,$2,now())
		ON CONFLICT (magnet) DO UPDATE SET peek=EXCLUDED.peek, created_at=now()`, magnet, jsonArg(peek))
	return err
}

// ------------------------ Очередь скачивания (воркер) ---------------------- //

// ClaimQueuedOrder атомарно забирает заказ из очереди: два воркера не начнут
// качать один и тот же файл.
func (s *Store) ClaimQueuedOrder(ctx context.Context) (*Order, error) {
	var id string
	err := s.Pool.QueryRow(ctx, `
		UPDATE orders SET status = 'downloading', progress = 0, updated_at = now()
		WHERE id = (
			SELECT id FROM orders WHERE status = 'queued' ORDER BY created_at
			LIMIT 1 FOR UPDATE SKIP LOCKED
		)
		RETURNING id`).Scan(&id)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return s.OrderByID(ctx, id)
}

// RequeueStale возвращает в очередь заказы, застрявшие в downloading
// (демон aria2 перезапустился и не помнит их gid).
func (s *Store) RequeueStale(ctx context.Context) (int, error) {
	tag, err := s.Pool.Exec(ctx, `
		UPDATE orders SET status = 'queued', progress = 0, updated_at = now()
		WHERE status = 'downloading'`)
	if err != nil {
		return 0, err
	}
	return int(tag.RowsAffected()), nil
}

// JobCounts — состояние очереди работ в общей базе (для /internal/stats).
func (s *Store) JobCounts(ctx context.Context) (int, int, int, error) {
	var queued, running, failed int
	err := s.Pool.QueryRow(ctx, `
		SELECT
		  (SELECT COUNT(*) FROM media_jobs WHERE status='queued'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status='running'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status='error')`).Scan(&queued, &running, &failed)
	return queued, running, failed, err
}

// CreateTask и DeleteTask — реализация интерфейса api.TaskReader для общей базы.
func (s *Store) CreateTask(ctx context.Context, o *OrderInput) error { return s.CreateOrder(ctx, o) }

func (s *Store) DeleteTask(ctx context.Context, id string) error { return s.DeleteOrder(ctx, id) }

// Ping — реализация интерфейса api.AssetStore для общей базы.
func (s *Store) Ping(ctx context.Context) error { return s.Pool.Ping(ctx) }

// TasksByIDs — реализация api.TaskReader для общей базы (режим без зеркала).
func (s *Store) TasksByIDs(ctx context.Context, ids []string) ([]map[string]any, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	rows, err := s.Pool.Query(ctx, `
		SELECT id, status, progress, file_path, file_size, preview, error, media_info
		FROM orders WHERE id = ANY($1::text[])`, ids)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []map[string]any{}
	for rows.Next() {
		var (
			id, status, filePath, preview, errText string
			progress                               float64
			size                                   int64
			mediaInfo                              []byte
		)
		if err := rows.Scan(&id, &status, &progress, &filePath, &size, &preview, &errText, &mediaInfo); err != nil {
			return nil, err
		}
		item := map[string]any{"id": id, "status": status, "progress": progress,
			"fileSize": size, "preview": preview, "error": errText}
		if len(mediaInfo) > 0 {
			item["mediaInfo"] = mediaInfo
		}
		out = append(out, item)
	}
	return out, rows.Err()
}
