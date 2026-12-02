// Package api — HTTP-слой data-сервиса.
//
// Публичные маршруты (/api/...) — тот же контракт, что отдавал FastAPI, чтобы
// фронт не менялся. Внутренние (/internal/...) — только для «мозга» (backend),
// закрыты общим секретом X-Data-Token.
package api

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"log/slog"

	"github.com/olokreaz/nnir/data/internal/config"
	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/media"
	"github.com/olokreaz/nnir/data/internal/torrent"
)

// JobStore — очередь фоновых работ: превью, вебкопии, HLS. Реализуется и общей
// базой (Store), и очередью в nnir_media (db.Jobs).
type JobStore interface {
	ClaimJob(ctx context.Context) (*db.Job, error)
	FinishJob(ctx context.Context, id int64, jobErr string) error
	JobCounts(ctx context.Context) (queued, running, failed int, err error)
	EnqueueJob(ctx context.Context, kind, orderID, file string, episode int) error
}

// TaskReader — чтение заказа для стриминга. Реализуется и общей базой
// (Store), и собственной базой data (db.Tasks → nnir_media).
type TaskReader interface {
	OrderByID(ctx context.Context, id string) (*db.Order, error)
}

type Server struct {
	cfg     config.Config
	store   *db.Store
	jobs    JobStore
	tasks   TaskReader
	log     *slog.Logger
	paths   media.Paths
	torrent *torrent.RPC
	usage   usageCache
	regMu   sync.Mutex
	regcs   map[string]regCode
	hlsDir  string // корень HLS-раздач (внутри Streams)
}

type regCode struct {
	Code    string
	Name    string
	Email   string
	Pass    string
	Expires time.Time
}

func New(cfg config.Config, store *db.Store, log *slog.Logger) *Server {
	srv := &Server{
		cfg:   cfg,
		store: store,
		jobs:  store,
		tasks: store,
		log:   log,
		paths: media.Paths{FFmpeg: cfg.FFmpegPath, FFprobe: cfg.FFprobePath, Streams: cfg.StreamsDir},
		regcs: map[string]regCode{},
	}
	return srv
}

// SetJobs переключает очередь работ на другую базу (шаг 9 разделения).
func (s *Server) SetJobs(jobs JobStore) { s.jobs = jobs }

// SetTasks переключает чтение заказов для стриминга на базу data (шаг 11).
func (s *Server) SetTasks(tasks TaskReader) { s.tasks = tasks }

// Handler собирает маршруты. Пути повторяют FastAPI-версию один в один.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()

	// --- Авторизация и сессия ---
	mux.HandleFunc("POST /api/auth/register", s.register)
	mux.HandleFunc("POST /api/auth/verify", s.verify)
	mux.HandleFunc("POST /api/auth/login", s.login)
	mux.HandleFunc("POST /api/auth/logout", s.logout)
	mux.HandleFunc("GET /api/auth/me", s.me)

	// --- Пользовательские данные ---
	mux.HandleFunc("GET /api/favorites", s.favorites)
	mux.HandleFunc("POST /api/titles/{id}/like", s.like)
	mux.HandleFunc("GET /api/comments", s.comments)
	mux.HandleFunc("POST /api/comments", s.addComment)
	mux.HandleFunc("GET /api/watch", s.watchList)
	mux.HandleFunc("POST /api/watch", s.watchSave)
	mux.HandleFunc("GET /api/activity", s.activityList)
	mux.HandleFunc("POST /api/activity", s.activityLog)

	// --- Заказы: чтение и удаление (создание — «мозг», там поиск раздачи) ---
	mux.HandleFunc("GET /api/orders", s.myOrders)
	mux.HandleFunc("DELETE /api/orders/{id}", s.deleteOrder)
	mux.HandleFunc("GET /api/admin/users", s.adminUsers)
	mux.HandleFunc("PATCH /api/admin/users/{id}", s.adminUserPatch)
	mux.HandleFunc("GET /api/admin/stats", s.adminStats)
	mux.HandleFunc("GET /api/admin/orders", s.adminOrders)
	mux.HandleFunc("DELETE /api/admin/orders/{id}", s.adminDeleteOrder)
	mux.HandleFunc("POST /api/admin/orders/{id}/webcopy", s.adminWebcopy)
	mux.HandleFunc("POST /api/admin/upload", s.adminUpload)

	// --- Стриминг, кадры, главы, HLS ---
	mux.HandleFunc("GET /api/stream/{id}", s.stream)
	mux.HandleFunc("GET /api/stream/{id}/preview", s.preview)
	mux.HandleFunc("GET /api/stream/{id}/episode-preview", s.episodePreview)
	mux.HandleFunc("GET /api/stream/{id}/chapters", s.chaptersJSON)
	mux.HandleFunc("GET /api/stream/{id}/chapters.vtt", s.chaptersVTT)
	mux.HandleFunc("GET /api/stream/{id}/hls/{ep}/{file}", s.hlsFile)

	// --- Статика артефактов ---
	mux.HandleFunc("GET /posters/{name}", s.servePoster)
	mux.HandleFunc("GET /media/{path...}", s.serveMedia)

	// --- Внутренний API для «мозга» ---
	mux.HandleFunc("POST /internal/titles", s.requireInternal(s.iUpsertTitles))
	mux.HandleFunc("GET /internal/titles", s.requireInternal(s.iListTitles))
	mux.HandleFunc("GET /internal/titles/{id}", s.requireInternal(s.iTitle))
	mux.HandleFunc("POST /internal/external-titles", s.requireInternal(s.iPutExternal))
	mux.HandleFunc("GET /internal/external-titles", s.requireInternal(s.iListExternal))
	mux.HandleFunc("GET /internal/external-titles/{id}", s.requireInternal(s.iExternal))
	mux.HandleFunc("POST /internal/orders", s.requireInternal(s.iCreateOrder))
	mux.HandleFunc("PATCH /internal/orders/{id}", s.requireInternal(s.iPatchOrder))
	mux.HandleFunc("GET /internal/orders", s.requireInternal(s.iListOrders))
	mux.HandleFunc("GET /internal/orders/{id}", s.requireInternal(s.iOrder))
	mux.HandleFunc("POST /internal/jobs", s.requireInternal(s.iEnqueueJob))
	mux.HandleFunc("POST /internal/assets/fetch", s.requireInternal(s.iFetchAsset))
	mux.HandleFunc("POST /internal/discover/seen", s.requireInternal(s.iSeen))
	mux.HandleFunc("GET /internal/discover/seen", s.requireInternal(s.iSeenList))
	mux.HandleFunc("POST /internal/discover/runs", s.requireInternal(s.iRunStart))
	mux.HandleFunc("PATCH /internal/discover/runs/{id}", s.requireInternal(s.iRunUpdate))
	mux.HandleFunc("GET /internal/discover/runs", s.requireInternal(s.iRuns))
	mux.HandleFunc("GET /internal/peek", s.requireInternal(s.iPeekGet))
	mux.HandleFunc("PUT /internal/peek", s.requireInternal(s.iPeekPut))
	mux.HandleFunc("GET /internal/stats", s.requireInternal(s.iStats))
	mux.HandleFunc("GET /internal/health", s.requireInternal(s.iHealth))
	mux.HandleFunc("POST /internal/torrent/peek", s.requireInternal(s.iTorrentPeek))
	mux.HandleFunc("POST /internal/activity", s.requireInternal(s.iActivity))

	return s.withMiddleware(mux)
}

// withMiddleware: логи, паника, CORS (в прежней версии — allow_origins=["*"]).
func (s *Server) withMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		w.Header().Set("Access-Control-Allow-Origin", "*")
		w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
		w.Header().Set("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Data-Token")
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}

		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		defer func() {
			if p := recover(); p != nil {
				s.log.Error("panic", "err", p, "path", r.URL.Path)
				if !rec.wrote {
					fail(rec, http.StatusInternalServerError, "Внутренняя ошибка сервера")
				}
			}
			s.log.Info("http", "method", r.Method, "path", r.URL.Path,
				"status", rec.status, "bytes", rec.bytes, "ms", time.Since(start).Milliseconds())
		}()
		next.ServeHTTP(rec, r)
	})
}

type statusRecorder struct {
	http.ResponseWriter
	status int
	bytes  int
	wrote  bool
}

func (r *statusRecorder) WriteHeader(code int) {
	if r.wrote {
		return
	}
	r.status = code
	r.wrote = true
	r.ResponseWriter.WriteHeader(code)
}

func (r *statusRecorder) Write(b []byte) (int, error) {
	if !r.wrote {
		r.WriteHeader(http.StatusOK)
	}
	n, err := r.ResponseWriter.Write(b)
	r.bytes += n
	return n, err
}

// ------------------------------- JSON-хелперы ------------------------------ //

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	if v != nil {
		enc := json.NewEncoder(w)
		enc.SetEscapeHTML(false)
		_ = enc.Encode(v)
	}
}

// fail повторяет формат ошибок FastAPI: {"detail": "..."}.
func fail(w http.ResponseWriter, status int, detail string) {
	writeJSON(w, status, map[string]string{"detail": detail})
}

func decode(r *http.Request, v any) error {
	defer r.Body.Close()
	dec := json.NewDecoder(io.LimitReader(r.Body, 1<<20))
	dec.DisallowUnknownFields()
	return dec.Decode(v)
}

// ------------------------------- Авторизация ------------------------------- //

var errUnauthorized = errors.New("нет авторизации")

// bearerOrCookie достаёт токен: Authorization: Bearer, затем cookie сессии.
func (s *Server) bearerOrCookie(r *http.Request) string {
	if h := r.Header.Get("Authorization"); strings.HasPrefix(strings.ToLower(h), "bearer ") {
		if tok := strings.TrimSpace(h[7:]); tok != "" {
			return tok
		}
	}
	if s.cfg.TrustCookies {
		if c, err := r.Cookie(s.cfg.CookieName); err == nil {
			return strings.TrimSpace(c.Value)
		}
	}
	return ""
}

// streamToken — то же, но для <video>/<track>: токен может прийти в ?token=.
func (s *Server) streamToken(r *http.Request) string {
	if tok := s.bearerOrCookie(r); tok != "" {
		return tok
	}
	return strings.TrimSpace(r.URL.Query().Get("token"))
}

// brainUser спрашивает сессию у «мозга»: он владелец таблицы sessions, а data
// при этом не нужно собственное соединение с nnir_core ради стриминга.
func (s *Server) brainUser(ctx context.Context, token string) (*db.User, error) {
	if s.cfg.BrainURL == "" {
		return nil, errUnauthorized
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.cfg.BrainURL+"/internal/session", nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("X-Data-Token", s.cfg.InternalToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return nil, errUnauthorized
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("мозг: сессия HTTP %d", resp.StatusCode)
	}
	var dto struct {
		ID          string `json:"id"`
		Name        string `json:"name"`
		Email       string `json:"email"`
		AvatarColor string `json:"avatarColor"`
		IsAdmin     bool   `json:"isAdmin"`
		Banned      bool   `json:"banned"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&dto); err != nil {
		return nil, err
	}
	if dto.ID == "" {
		return nil, errUnauthorized
	}
	return &db.User{ID: dto.ID, Name: dto.Name, Email: dto.Email,
		AvatarColor: dto.AvatarColor, IsAdmin: dto.IsAdmin, Banned: dto.Banned}, nil
}

func (s *Server) userByToken(ctx context.Context, token string) (*db.User, error) {
	if token == "" {
		return nil, errUnauthorized
	}
	// Сначала спрашиваем мозг (он владелец сессий); если он недоступен —
	// падаем обратно на свою таблицу, чтобы стриминг не умер вместе с api.
	if s.cfg.BrainURL != "" {
		if u, err := s.brainUser(ctx, token); err == nil {
			return u, nil
		} else if errors.Is(err, errUnauthorized) {
			return nil, errUnauthorized
		} else {
			s.log.Warn("сессия через мозг недоступна, смотрю свою таблицу", "err", err)
		}
	}
	u, err := s.store.UserBySession(ctx, token)
	if err != nil {
		if errors.Is(err, db.ErrNotFound) {
			return nil, errUnauthorized
		}
		return nil, err
	}
	return u, nil
}

// requireUser — пользователь из запроса или 401 с текстом как в FastAPI.
func (s *Server) requireUser(w http.ResponseWriter, r *http.Request, stream bool) (*db.User, bool) {
	token := s.bearerOrCookie(r)
	if stream {
		token = s.streamToken(r)
	}
	u, err := s.userByToken(r.Context(), token)
	if err == nil && u.Banned {
		fail(w, http.StatusForbidden, "Аккаунт заблокирован администратором.")
		return nil, false
	}
	if err != nil {
		if stream {
			fail(w, http.StatusUnauthorized, "Требуется авторизация (?token=… или cookie).")
		} else {
			fail(w, http.StatusUnauthorized, "Требуется авторизация (Bearer-токен или cookie сессии).")
		}
		return nil, false
	}
	return u, true
}

func (s *Server) requireAdmin(w http.ResponseWriter, r *http.Request) (*db.User, bool) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return nil, false
	}
	if !u.IsAdmin {
		fail(w, http.StatusForbidden, "Нужны права администратора.")
		return nil, false
	}
	return u, true
}

// SetTorrent подключает клиент aria2 (если торрент-движок включён).
func (s *Server) SetTorrent(rpc *torrent.RPC) { s.torrent = rpc }

// requireInternal проверяет общий секрет «мозга».
func (s *Server) requireInternal(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if s.cfg.InternalToken == "" {
			fail(w, http.StatusServiceUnavailable, "NNIR_DATA_TOKEN не настроен")
			return
		}
		given := r.Header.Get("X-Data-Token")
		if given == "" {
			given = strings.TrimSpace(r.URL.Query().Get("token"))
		}
		if given != s.cfg.InternalToken {
			fail(w, http.StatusUnauthorized, "неверный внутренний токен")
			return
		}
		next(w, r)
	}
}

// --------------------------------- Мелочи ---------------------------------- //

func atoiDefault(s string, def int) int {
	if s == "" {
		return def
	}
	n, err := strconv.Atoi(s)
	if err != nil {
		return def
	}
	return n
}

// jsonOr — сырой JSON из базы в ответ; пустое значение → подстановка.
func jsonOr(raw []byte, def string) json.RawMessage {
	if len(raw) == 0 {
		return json.RawMessage(def)
	}
	return json.RawMessage(raw)
}

func nowISO(t time.Time) string { return t.UTC().Format(time.RFC3339) }

func nowUTC() time.Time { return time.Now().UTC() }

func unmarshalJSON(b []byte, v any) error { return json.Unmarshal(b, v) }

// marshalJSON — компактный JSON без экранирования HTML.
func marshalJSON(v any) (string, error) {
	var b strings.Builder
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return "", err
	}
	return strings.TrimRight(b.String(), "\n"), nil
}
