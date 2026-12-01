package api

import (
	"errors"
	"net/http"
	"strings"

	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/passwd"
)

// ------------------------------- Избранное --------------------------------- //

func (s *Server) favorites(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	ids, err := s.store.FavoriteIDs(r.Context(), u.ID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ids": ids})
}

// like — переключатель лайка. Лайкать можно и внешний тайтл (shi…/tt… из
// поиска), поэтому проверяем и каталог, и external_titles.
func (s *Server) like(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	titleID := r.PathValue("id")
	exists, err := s.store.TitleExists(r.Context(), titleID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if !exists {
		if _, err := s.store.ExternalTitleByID(r.Context(), titleID); err != nil {
			fail(w, http.StatusNotFound, "Тайтл не найден")
			return
		}
	}
	liked, likes, err := s.store.ToggleFavorite(r.Context(), u.ID, titleID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if liked {
		_ = s.store.LogActivity(r.Context(), u.ID, "favorite", titleID, "")
	}
	writeJSON(w, http.StatusOK, map[string]any{"liked": liked, "likes": likes})
}

// ------------------------------ Комментарии -------------------------------- //

func (s *Server) comments(w http.ResponseWriter, r *http.Request) {
	titleID := strings.TrimSpace(r.URL.Query().Get("title"))
	list, err := s.store.ListComments(r.Context(), titleID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, list)
}

type commentIn struct {
	Text string `json:"text"`
}

func (s *Server) addComment(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	titleID := strings.TrimSpace(r.URL.Query().Get("title_id"))
	if titleID == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужен параметр ?title_id=")
		return
	}
	var in commentIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: text")
		return
	}
	in.Text = strings.TrimSpace(in.Text)
	if in.Text == "" || len([]rune(in.Text)) > 1000 {
		fail(w, http.StatusUnprocessableEntity, "Комментарий: от 1 до 1000 символов")
		return
	}
	if exists, err := s.store.TitleExists(r.Context(), titleID); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	} else if !exists {
		fail(w, http.StatusNotFound, "Тайтл не найден")
		return
	}

	id, err := passwd.RandomToken("c-", 6)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось сохранить комментарий")
		return
	}
	c := &db.Comment{ID: id, TitleID: titleID, AuthorID: u.ID, AuthorName: u.Name,
		AuthorColor: u.AvatarColor, Text: in.Text}
	if err := s.store.AddComment(r.Context(), c); err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось сохранить комментарий")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"id": c.ID, "titleId": c.TitleID, "authorId": c.AuthorID, "authorName": c.AuthorName,
		"authorColor": c.AuthorColor, "text": c.Text, "createdAt": nowISO(nowUTC()), "likes": 0,
	})
}

// -------------------------- Прогресс просмотра ----------------------------- //

func (s *Server) watchList(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	list, err := s.store.ListWatch(r.Context(), u.ID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, wrow := range list {
		out = append(out, map[string]any{
			"titleId": wrow.TitleID, "progress": wrow.Progress, "episode": wrow.Episode,
			"position": wrow.Position, "duration": wrow.Duration, "updatedAt": nowISO(wrow.UpdatedAt),
		})
	}
	writeJSON(w, http.StatusOK, out)
}

type watchIn struct {
	TitleID  string `json:"titleId"`
	Progress int    `json:"progress"`
	Episode  int    `json:"episode"`
	Position int    `json:"position"`
	Duration int    `json:"duration"`
}

func (s *Server) watchSave(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	var in watchIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: titleId, progress, episode, position, duration")
		return
	}
	if in.Progress < 0 || in.Progress > 100 || in.Episode < 1 || in.Position < 0 || in.Duration < 0 {
		fail(w, http.StatusUnprocessableEntity, "Некорректные значения прогресса")
		return
	}
	exists, err := s.store.TitleExists(r.Context(), in.TitleID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if !exists {
		if _, err := s.store.ExternalTitleByID(r.Context(), in.TitleID); err != nil {
			fail(w, http.StatusNotFound, "Тайтл не найден")
			return
		}
	}
	if err := s.store.UpsertWatch(r.Context(), u.ID, db.Watch{
		TitleID: in.TitleID, Progress: in.Progress, Episode: in.Episode,
		Position: in.Position, Duration: in.Duration,
	}); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	_ = s.store.LogActivity(r.Context(), u.ID, "watch", in.TitleID, "")
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

// ------------------------------- Активность -------------------------------- //

func (s *Server) activityList(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	list, err := s.store.ListActivity(r.Context(), u.ID, 50)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, a := range list {
		out = append(out, map[string]any{
			"type": a.Type, "titleId": a.TitleID, "detail": a.Detail, "createdAt": nowISO(a.CreatedAt),
		})
	}
	writeJSON(w, http.StatusOK, out)
}

type activityIn struct {
	Type    string `json:"type"`
	TitleID string `json:"titleId"`
	Detail  string `json:"detail"`
}

func (s *Server) activityLog(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	var in activityIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: type, titleId, detail")
		return
	}
	switch in.Type {
	case "watch", "order", "favorite", "magnet":
	default:
		fail(w, http.StatusUnprocessableEntity, "type: watch|order|favorite|magnet")
		return
	}
	detail := in.Detail
	if len([]rune(detail)) > 120 {
		detail = string([]rune(detail)[:120])
	}
	if err := s.store.LogActivity(r.Context(), u.ID, in.Type, in.TitleID, detail); err != nil && !errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}
