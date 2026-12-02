package api

import (
	"context"
	"errors"
	"io/fs"
	"net/http"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/olokreaz/nnir/data/internal/db"
)

// Объём заказов считается обходом папок: в базе нет размеров веб-копий, HLS и
// превью, а именно они и занимают место. Обход дешёвый (метаданные), но на
// сотнях тысяч файлов его не хочется повторять на каждое открытие панели —
// держим результат минуту.
type usageCache struct {
	mu   sync.Mutex
	at   time.Time
	size int64
}

func (s *Server) diskUsage(ctx context.Context) int64 {
	s.usage.mu.Lock()
	if time.Since(s.usage.at) < time.Minute {
		v := s.usage.size
		s.usage.mu.Unlock()
		return v
	}
	s.usage.mu.Unlock()

	paths, err := s.store.OrderDirs(ctx)
	if err != nil {
		return 0
	}
	root := filepath.Clean(s.cfg.StreamsDir) + string(filepath.Separator)
	seen := make(map[string]bool, len(paths))
	var total int64
	for _, p := range paths {
		dir := filepath.Dir(p)
		if seen[dir] || !strings.HasPrefix(dir+string(filepath.Separator), root) {
			continue
		}
		seen[dir] = true
		_ = filepath.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
			if err != nil || d == nil || d.IsDir() {
				return nil
			}
			if info, err := d.Info(); err == nil {
				total += info.Size()
			}
			return nil
		})
	}

	s.usage.mu.Lock()
	s.usage.size, s.usage.at = total, time.Now()
	s.usage.mu.Unlock()
	return total
}

// AdminUserDTO — строка списка пользователей для админки.
type AdminUserDTO struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Email     string `json:"email"`
	IsAdmin   bool   `json:"isAdmin"`
	Banned    bool   `json:"banned"`
	CreatedAt string `json:"createdAt"`
	Orders    int    `json:"orders"`
	LastSeen  string `json:"lastSeen,omitempty"`
}

// adminUsers — GET /api/admin/users?q=&admins=1&ordered=1.
// Поиск по имени/email, фильтры «только админы» и «только с заказами».
func (s *Server) adminUsers(w http.ResponseWriter, r *http.Request) {
	if _, ok := s.requireAdmin(w, r); !ok {
		return
	}
	q := strings.TrimSpace(r.URL.Query().Get("q"))
	onlyAdmins := r.URL.Query().Get("admins") == "1"
	onlyOrdered := r.URL.Query().Get("ordered") == "1"
	list, err := s.store.ListUsers(r.Context(), q, onlyAdmins, onlyOrdered)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось прочитать пользователей")
		return
	}
	out := make([]AdminUserDTO, 0, len(list))
	for _, u := range list {
		dto := AdminUserDTO{
			ID: u.ID, Name: u.Name, Email: u.Email, IsAdmin: u.IsAdmin, Banned: u.Banned,
			CreatedAt: u.CreatedAt.UTC().Format("2006-01-02T15:04:05Z"),
			Orders:    u.Orders,
		}
		if u.LastSeen != nil {
			dto.LastSeen = u.LastSeen.UTC().Format("2006-01-02T15:04:05Z")
		}
		out = append(out, dto)
	}
	writeJSON(w, http.StatusOK, map[string]any{"users": out, "total": len(out)})
}

type userFlagsIn struct {
	IsAdmin *bool `json:"isAdmin,omitempty"`
	Banned  *bool `json:"banned,omitempty"`
}

// adminUserPatch — PATCH /api/admin/users/{id}: выдать/снять админа, забанить.
// Себя разжаловать или заблокировать нельзя — иначе панель останется без
// единственного админа.
func (s *Server) adminUserPatch(w http.ResponseWriter, r *http.Request) {
	me, ok := s.requireAdmin(w, r)
	if !ok {
		return
	}
	id := r.PathValue("id")
	var in userFlagsIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: isAdmin, banned")
		return
	}
	if in.IsAdmin == nil && in.Banned == nil {
		fail(w, http.StatusUnprocessableEntity, "Нечего менять: isAdmin или banned")
		return
	}
	if id == me.ID {
		fail(w, http.StatusConflict, "Свой аккаунт менять нельзя: снимите права с другого админа.")
		return
	}
	u, err := s.store.SetUserFlags(r.Context(), id, in.IsAdmin, in.Banned)
	if err != nil {
		if errors.Is(err, db.ErrNotFound) {
			fail(w, http.StatusNotFound, "Пользователь не найден")
			return
		}
		fail(w, http.StatusInternalServerError, "Не удалось сохранить")
		return
	}
	// Бан — ещё и выкидываем все сессии, чтобы человек не дожил до их конца.
	if in.Banned != nil && *in.Banned {
		_ = s.store.DeleteSessionsForUser(r.Context(), u.ID)
	}
	writeJSON(w, http.StatusOK, map[string]any{"user": map[string]any{
		"id": u.ID, "name": u.Name, "email": u.Email, "isAdmin": u.IsAdmin, "banned": u.Banned,
	}})
}

// adminStats — GET /api/admin/stats: счётчики для дашборда.
func (s *Server) adminStats(w http.ResponseWriter, r *http.Request) {
	if _, ok := s.requireAdmin(w, r); !ok {
		return
	}
	stats, err := s.store.Stats(r.Context())
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось собрать статистику")
		return
	}
	// Реальный объём папок заказов (видео + веб-копии + HLS + превью).
	stats.Bytes = s.diskUsage(r.Context())
	writeJSON(w, http.StatusOK, stats)
}
