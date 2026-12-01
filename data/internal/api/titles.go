package api

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/olokreaz/nnir/data/internal/db"
)

// absAsset приводит путь картинки к абсолютному: в старом каталоге часть
// постеров записана как 'img/kuhnya.jpg' и на вложенных маршрутах давала 404.
func absAsset(v string) string {
	v = strings.TrimSpace(v)
	if v == "" {
		return ""
	}
	if strings.HasPrefix(v, "http://") || strings.HasPrefix(v, "https://") || strings.HasPrefix(v, "/") {
		return v
	}
	return "/" + v
}

// titleDTO — модель Title фронта: ровно те поля, что отдавал FastAPI.
func titleDTO(t db.Title) map[string]any {
	stills := []string{}
	_ = json.Unmarshal(t.Stills, &stills)
	absStills := make([]string, 0, len(stills))
	for _, s := range stills {
		absStills = append(absStills, absAsset(s))
	}
	dto := map[string]any{
		"id":          t.ID,
		"title":       t.Title,
		"year":        t.Year,
		"genre":       t.Genre,
		"rating":      t.Rating,
		"category":    t.Category,
		"description": t.Description,
		"poster":      absAsset(t.Poster),
		"likes":       t.Likes,
		"addedAt":     nowISO(t.AddedAt),
		"cast":        jsonOr(t.Cast, "[]"),
		"tags":        jsonOr(t.Tags, "[]"),
		"awards":      jsonOr(t.Awards, "[]"),
		"stills":      absStills,
		"aiSummary":   t.AISummary,
		"featured":    t.Featured,
	}
	if t.Duration != nil {
		dto["duration"] = *t.Duration
	}
	if t.Seasons != nil {
		dto["seasons"] = *t.Seasons
	}
	if len(t.Stills) == 0 {
		dto["stills"] = []string{}
	}
	return dto
}

// titleInternalDTO — расширенная форма для «мозга»: внешние id, OMDB-ответ,
// резолв IMDb. Фронт этого не видит.
func titleInternalDTO(t db.Title) map[string]any {
	dto := titleDTO(t)
	dto["backdrop"] = absAsset(t.Backdrop)
	dto["imdbId"] = t.IMDbID
	dto["tmdbId"] = t.TMDBID
	dto["kpId"] = t.KPID
	dto["shikimoriId"] = t.ShikimoriID
	dto["omdb"] = jsonOr(t.OMDB, "null")
	dto["omdbError"] = t.OMDBError
	dto["lookupImdbId"] = t.LookupIMDbID
	dto["lookupSource"] = t.LookupSource
	if t.OMDBFetched != nil {
		dto["omdbFetchedAt"] = nowISO(*t.OMDBFetched)
	} else {
		dto["omdbFetchedAt"] = nil
	}
	return dto
}

// ------------------------------- Внутренний -------------------------------- //

type titlesIn struct {
	Titles []db.TitleInput `json:"titles"`
}

// iUpsertTitles — «мозг» присылает пачку тайтлов (наполнение/обогащение).
func (s *Server) iUpsertTitles(w http.ResponseWriter, r *http.Request) {
	var in titlesIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: {\"titles\": [...]}")
		return
	}
	for i := range in.Titles {
		if strings.TrimSpace(in.Titles[i].ID) == "" {
			fail(w, http.StatusUnprocessableEntity, "У каждого тайтла должен быть id")
			return
		}
	}
	if err := s.store.UpsertTitles(r.Context(), in.Titles); err != nil {
		s.log.Error("upsert titles", "err", err)
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]int{"upserted": len(in.Titles)})
}

func (s *Server) iListTitles(w http.ResponseWriter, r *http.Request) {
	idsParam := strings.TrimSpace(r.URL.Query().Get("ids"))
	var titles []db.Title
	var err error
	if idsParam != "" {
		ids := strings.Split(idsParam, ",")
		titles, err = s.store.TitlesByIDs(r.Context(), ids)
	} else {
		titles, err = s.store.ListTitles(r.Context())
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(titles))
	for _, t := range titles {
		out = append(out, titleInternalDTO(t))
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) iTitle(w http.ResponseWriter, r *http.Request) {
	t, err := s.store.TitleByID(r.Context(), r.PathValue("id"))
	if errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Тайтл не найден")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, titleInternalDTO(*t))
}

type externalIn struct {
	IMDbID      string          `json:"imdbId"`
	OMDB        json.RawMessage `json:"omdb"`
	PosterLocal string          `json:"posterLocal"`
	SourceQuery string          `json:"sourceQuery"`
}

func (s *Server) iPutExternal(w http.ResponseWriter, r *http.Request) {
	var in externalIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: imdbId, omdb")
		return
	}
	if strings.TrimSpace(in.IMDbID) == "" || len(in.OMDB) == 0 {
		fail(w, http.StatusUnprocessableEntity, "Нужны imdbId и omdb")
		return
	}
	e := &db.ExternalTitle{IMDbID: in.IMDbID, OMDB: []byte(in.OMDB),
		PosterLocal: in.PosterLocal, SourceQuery: in.SourceQuery}
	if err := s.store.PutExternalTitle(r.Context(), e); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func (s *Server) iListExternal(w http.ResponseWriter, r *http.Request) {
	list, err := s.store.ListExternalTitles(r.Context())
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, e := range list {
		out = append(out, map[string]any{
			"imdbId": e.IMDbID, "omdb": jsonOr(e.OMDB, "{}"), "posterLocal": absAsset(e.PosterLocal),
			"fetchedAt": nowISO(e.FetchedAt), "sourceQuery": e.SourceQuery,
		})
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) iExternal(w http.ResponseWriter, r *http.Request) {
	e, err := s.store.ExternalTitleByID(r.Context(), r.PathValue("id"))
	if errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Тайтл не найден")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"imdbId": e.IMDbID, "omdb": jsonOr(e.OMDB, "{}"), "posterLocal": absAsset(e.PosterLocal),
		"fetchedAt": nowISO(e.FetchedAt), "sourceQuery": e.SourceQuery,
	})
}
