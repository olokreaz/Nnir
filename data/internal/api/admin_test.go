package api

import (
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/olokreaz/nnir/data/internal/config"
)

// brainStub изображает GET /internal/session: токен → ответ мозга.
func brainStub(t *testing.T) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Data-Token") != "secret" {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		switch strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ") {
		case "admin":
			_, _ = io.WriteString(w, `{"id":"u-admin","name":"A","isAdmin":true}`)
		case "banned":
			_, _ = io.WriteString(w, `{"id":"u-banned","name":"B","isAdmin":true,"banned":true}`)
		case "user":
			_, _ = io.WriteString(w, `{"id":"u-user","name":"U","isAdmin":false}`)
		default:
			w.WriteHeader(http.StatusUnauthorized)
		}
	}))
	t.Cleanup(srv.Close)
	return srv
}

func newTestServer(t *testing.T) *Server {
	t.Helper()
	return New(
		config.Config{BrainURL: brainStub(t).URL, InternalToken: "secret"},
		nil,
		slog.New(slog.NewTextHandler(io.Discard, nil)),
	)
}

// Админские пути для чужих должны выглядеть как несуществующие: 404, а не
// 401/403. Иначе ответ подтверждает, что админка есть, и приглашает перебор.
func TestAdminRoutesHiddenFromOutsiders(t *testing.T) {
	srv := newTestServer(t)
	h := srv.Handler()

	cases := []struct {
		name  string
		token string
	}{
		{"аноним", ""},
		{"обычный пользователь", "user"},
		{"забаненный админ", "banned"},
		{"просроченный токен", "expired"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			for _, path := range []string{"/api/admin/upload?title_id=x", "/api/admin/orders/d-1/webcopy"} {
				req := httptest.NewRequest(http.MethodPost, path, nil)
				if c.token != "" {
					req.Header.Set("Authorization", "Bearer "+c.token)
				}
				rec := httptest.NewRecorder()
				h.ServeHTTP(rec, req)
				if rec.Code != http.StatusNotFound {
					t.Fatalf("%s: код %d, ждали 404 (%s)", path, rec.Code, rec.Body.String())
				}
				if strings.Contains(rec.Body.String(), "админ") {
					t.Fatalf("%s: тело выдаёт админку: %s", path, rec.Body.String())
				}
			}
		})
	}
}

func TestAdminRouteReachesHandlerForAdmin(t *testing.T) {
	srv := newTestServer(t)
	req := httptest.NewRequest(http.MethodPost, "/api/admin/upload?title_id=x", nil)
	req.Header.Set("Authorization", "Bearer admin")
	rec := httptest.NewRecorder()
	// Без multipart-тела обработчик ответит 413/422 — главное, что это уже не 404.
	srv.requireAdmin(rec, req)
	if rec.Code == http.StatusNotFound {
		t.Fatalf("админ получил 404")
	}
}

// Обычные закрытые разделы (стриминг, заказы) по-прежнему просят войти.
func TestStreamAsksForLogin(t *testing.T) {
	srv := newTestServer(t)
	req := httptest.NewRequest(http.MethodGet, "/api/stream/d-1", nil)
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("код %d, ждали 401", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "Требуется авторизация") {
		t.Fatalf("тело не просит войти: %s", rec.Body.String())
	}
}
