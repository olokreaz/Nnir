package api

import (
	"encoding/json"
	"errors"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/olokreaz/nnir/data/internal/media"

	"github.com/olokreaz/nnir/data/internal/db"
)

// -------------------------------- Заказы ---------------------------------- //

// iCreateOrder — «мозг» нашёл раздачу и создаёт заказ в базе данных.
func (s *Server) iCreateOrder(w http.ResponseWriter, r *http.Request) {
	var in db.OrderInput
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON заказа")
		return
	}
	if in.ID == "" || in.UserID == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужны id и userId")
		return
	}
	if err := s.store.CreateOrder(r.Context(), &in); err != nil {
		s.log.Error("create order", "err", err)
		fail(w, http.StatusInternalServerError, "Не удалось создать заказ")
		return
	}
	o, err := s.store.OrderByID(r.Context(), in.ID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if o.Status == "ready" {
		s.scheduleOrderMedia(r, o)
	}
	writeJSON(w, http.StatusOK, orderDTO(*o))
}

// iPatchOrder — прогресс/статус/files от воркера; статус ready включает
// фоновую обработку (превью, веб-копия, HLS).
func (s *Server) iPatchOrder(w http.ResponseWriter, r *http.Request) {
	var in db.OrderInput
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON заказа")
		return
	}
	id := r.PathValue("id")
	if err := s.store.UpdateOrder(r.Context(), id, &in); err != nil {
		if errors.Is(err, db.ErrNotFound) {
			fail(w, http.StatusNotFound, "Заказ не найден")
			return
		}
		s.log.Error("patch order", "err", err)
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	o, err := s.store.OrderByID(r.Context(), id)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if o.Status == "ready" && in.Status == "ready" {
		s.scheduleOrderMedia(r, o)
	}
	writeJSON(w, http.StatusOK, orderDTO(*o))
}

// scheduleOrderMedia ставит в очередь превью/веб-копию/HLS после готовности.
func (s *Server) scheduleOrderMedia(r *http.Request, o *db.Order) {
	files := s.orderFiles(o)
	for _, f := range files {
		_ = s.store.EnqueueJob(r.Context(), "preview", o.ID, f.Rel, f.Episode)
		if media.NeedWebCopy(r.Context(), s.paths, f.Rel) {
			_ = s.store.EnqueueJob(r.Context(), "webcopy", o.ID, f.Rel, f.Episode)
		}
		if s.cfg.HLSEnabled && media.NeedHLS(r.Context(), s.paths, f.Rel) {
			_ = s.store.EnqueueJob(r.Context(), "hls", o.ID, f.Rel, f.Episode)
		}
	}
}

func (s *Server) iOrder(w http.ResponseWriter, r *http.Request) {
	o, err := s.store.OrderByID(r.Context(), r.PathValue("id"))
	if errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Заказ не найден")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, orderDTO(*o))
}

func (s *Server) iListOrders(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	var list []db.Order
	var err error
	switch {
	case q.Get("id") != "":
		o, e := s.store.OrderByID(r.Context(), q.Get("id"))
		err = e
		if o != nil {
			list = []db.Order{*o}
		}
	case q.Get("user_id") != "":
		list, err = s.store.OrdersForUser(r.Context(), q.Get("user_id"))
	case q.Get("status") != "":
		list, err = s.store.OrdersByStatus(r.Context(), strings.Split(q.Get("status"), ",")...)
	default:
		list, err = s.store.AllOrders(r.Context())
	}
	if err != nil && !errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, o := range list {
		out = append(out, orderDTO(o))
	}
	writeJSON(w, http.StatusOK, out)
}

// --------------------------------- Задания -------------------------------- //

type jobIn struct {
	Kind    string `json:"kind"` // preview | webcopy | hls
	OrderID string `json:"orderId"`
	File    string `json:"file"`
	Episode int    `json:"episode"`
}

func (s *Server) iEnqueueJob(w http.ResponseWriter, r *http.Request) {
	var in jobIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: kind, orderId, file")
		return
	}
	switch in.Kind {
	case "preview", "webcopy", "hls":
	default:
		fail(w, http.StatusUnprocessableEntity, "kind: preview|webcopy|hls")
		return
	}
	if in.OrderID == "" || in.File == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужны orderId и file")
		return
	}
	if err := s.store.EnqueueJob(r.Context(), in.Kind, in.OrderID, in.File, in.Episode); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"queued": true})
}

// ------------------------------- Наполнение ------------------------------- //

type seenIn struct {
	Source   string `json:"source"`
	SourceID string `json:"sourceId"`
	TitleID  string `json:"titleId"`
	Status   string `json:"status"`
	Query    string `json:"query"`
}

func (s *Server) iSeen(w http.ResponseWriter, r *http.Request) {
	var in seenIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: source, sourceId, status")
		return
	}
	if in.Source == "" || in.SourceID == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужны source и sourceId")
		return
	}
	if in.Status == "" {
		in.Status = "seen"
	}
	if err := s.store.PutSeen(r.Context(), in.Source, in.SourceID, in.TitleID, in.Status, in.Query); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func (s *Server) iSeenList(w http.ResponseWriter, r *http.Request) {
	source := strings.TrimSpace(r.URL.Query().Get("source"))
	if source == "" {
		stats, err := s.store.SeenStats(r.Context())
		if err != nil {
			fail(w, http.StatusInternalServerError, "Ошибка базы данных")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"bySource": stats})
		return
	}
	ids, err := s.store.SeenIDs(r.Context(), source)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"source": source, "seen": ids})
}

func (s *Server) iRunStart(w http.ResponseWriter, r *http.Request) {
	id, err := s.store.StartRun(r.Context())
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]int64{"id": id})
}

type runIn struct {
	Queries  int    `json:"queries"`
	Found    int    `json:"found"`
	Added    int    `json:"added"`
	Skipped  int    `json:"skipped"`
	Errors   string `json:"errors"`
	Finished string `json:"finishedAt"`
}

func (s *Server) iRunUpdate(w http.ResponseWriter, r *http.Request) {
	var in runIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON прогона")
		return
	}
	id := int64(atoiDefault(r.PathValue("id"), 0))
	if err := s.store.UpdateRun(r.Context(), id, in.Queries, in.Found, in.Added, in.Skipped, in.Errors, in.Finished); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func (s *Server) iRuns(w http.ResponseWriter, r *http.Request) {
	limit := atoiDefault(r.URL.Query().Get("limit"), 10)
	runs, err := s.store.RecentRuns(r.Context(), limit)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, runs)
}

// ----------------------------- Кеш «заглянуть» ----------------------------- //

func (s *Server) iPeekGet(w http.ResponseWriter, r *http.Request) {
	magnet := strings.TrimSpace(r.URL.Query().Get("magnet"))
	if magnet == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужен параметр ?magnet=")
		return
	}
	peek, ok, err := s.store.PeekGet(r.Context(), magnet)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if !ok {
		fail(w, http.StatusNotFound, "Нет в кеше")
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_, _ = w.Write(peek)
}

type peekIn struct {
	Magnet string          `json:"magnet"`
	Peek   json.RawMessage `json:"peek"`
}

func (s *Server) iPeekPut(w http.ResponseWriter, r *http.Request) {
	var in peekIn
	if err := decode(r, &in); err != nil || in.Magnet == "" || len(in.Peek) == 0 {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: magnet, peek")
		return
	}
	if err := s.store.PeekPut(r.Context(), in.Magnet, []byte(in.Peek)); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

type torrentPeekReq struct {
	Magnet  string `json:"magnet"`
	Timeout int    `json:"timeout"`
}

// iTorrentPeek — «заглянуть в раздачу»: содержимое магнита без скачивания
// данных. aria2 живёт здесь, поэтому и peek — здесь; «мозг» только проксирует.
func (s *Server) iTorrentPeek(w http.ResponseWriter, r *http.Request) {
	if s.torrent == nil {
		fail(w, http.StatusServiceUnavailable, "торрент-движок выключен")
		return
	}
	var in torrentPeekReq
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: magnet")
		return
	}
	if in.Magnet == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужен magnet")
		return
	}
	timeout := in.Timeout
	if timeout <= 0 || timeout > 120 {
		timeout = 40
	}
	res, err := s.torrent.Peek(r.Context(), in.Magnet, s.cfg.StreamsDir, time.Duration(timeout)*time.Second)
	if err != nil {
		fail(w, http.StatusBadGateway, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, res)
}

type internalActivityIn struct {
	UserID  string `json:"userId"`
	Type    string `json:"type"`
	TitleID string `json:"titleId"`
	Detail  string `json:"detail"`
}

// iActivity — запись события в ленту от имени пользователя (заказ создаёт
// «мозг», а лента живёт в data).
func (s *Server) iActivity(w http.ResponseWriter, r *http.Request) {
	var in internalActivityIn
	if err := decode(r, &in); err != nil || in.UserID == "" || in.Type == "" {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: userId, type, titleId")
		return
	}
	if err := s.store.LogActivity(r.Context(), in.UserID, in.Type, in.TitleID, in.Detail); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func (s *Server) iHealth(w http.ResponseWriter, r *http.Request) {
	if err := s.store.Pool.Ping(r.Context()); err != nil {
		fail(w, http.StatusServiceUnavailable, "postgres недоступен")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"status": "ok", "service": "nnir-data", "streams": s.cfg.StreamsDir, "media": s.cfg.MediaDir,
	})
}


// ------------------------------- Статистика -------------------------------- //

// iStats отдаёт мозгу то, что видит только data: реальный объём папок заказов и
// состояние очереди работ. Счётчики каталога/пользователей мозг считает сам.
func (s *Server) iStats(w http.ResponseWriter, r *http.Request) {
	var queued, running, failed int
	err := s.store.Pool.QueryRow(r.Context(), `
		SELECT
		  (SELECT COUNT(*) FROM media_jobs WHERE status='queued'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status='running'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status='error')`).Scan(&queued, &running, &failed)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"bytes":       s.streamsUsage(),
		"jobsQueued":  queued,
		"jobsRunning": running,
		"jobsErrors":  failed,
	})
}

// streamsUsage — сумма всех файлов в папках заказов, с кешем на минуту.
// Считаем по каталогам на диске, а не по метаданным: в заказе лежит только
// основной файл, а сериал занимает в разы больше (веб-копии, HLS, превью).
func (s *Server) streamsUsage() int64 {
	s.usage.mu.Lock()
	if time.Since(s.usage.at) < time.Minute {
		v := s.usage.size
		s.usage.mu.Unlock()
		return v
	}
	s.usage.mu.Unlock()

	var total int64
	entries, err := os.ReadDir(s.cfg.StreamsDir)
	if err == nil {
		for _, e := range entries {
			if !e.IsDir() {
				continue
			}
			_ = filepath.WalkDir(filepath.Join(s.cfg.StreamsDir, e.Name()),
				func(_ string, d fs.DirEntry, err error) error {
					if err != nil || d == nil || d.IsDir() {
						return nil
					}
					if info, ierr := d.Info(); ierr == nil {
						total += info.Size()
					}
					return nil
				})
		}
	}
	s.usage.mu.Lock()
	s.usage.size, s.usage.at = total, time.Now()
	s.usage.mu.Unlock()
	return total
}
