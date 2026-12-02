package api

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/media"
	"github.com/olokreaz/nnir/data/internal/passwd"
)

// orderDTO — форма заказа для фронта (camelCase, как отдавал FastAPI).
// JSON-поля (alternatives/files/mediaInfo) отдаём сырыми, без base64.
func orderDTO(o db.Order) map[string]any {
	dto := map[string]any{
		"id":        o.ID,
		"userId":    o.UserID,
		"userName":  o.UserName,
		"userEmail": o.UserEmail,
		"titleId":   o.TitleID,
		"title":     o.Title,
		"episode":   o.Episode,
		"source":    o.Source,
		"magnet":    o.Magnet,
		"status":    o.Status,
		"progress":  o.Progress,
		// Только имя файла: абсолютный путь на сервере клиенту не нужен и
		// выдаёт структуру диска.
		"filePath":     filepath.Base(o.FilePath),
		"fileSize":     o.FileSize,
		"preview":      o.Preview,
		"error":        o.Error,
		"createdAt":    nowISO(o.CreatedAt),
		"updatedAt":    nowISO(o.UpdatedAt),
		"alternatives": jsonOr(o.Alternatives, "[]"),
		"torrentSize":  o.TorrentSize,
		"files":        jsonOr(o.Files, "[]"),
	}
	if len(o.MediaInfo) > 0 {
		dto["mediaInfo"] = jsonOr(o.MediaInfo, "{}")
	}
	return dto
}

func (s *Server) myOrders(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	list, err := s.store.OrdersForUser(r.Context(), u.ID)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, o := range list {
		out = append(out, orderDTO(o))
	}
	writeJSON(w, http.StatusOK, out)
}

// deleteOrder — пользователь отменяет свой заказ, пока тот не пошёл в работу.
func (s *Server) deleteOrder(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	o, err := s.store.OrderByID(r.Context(), r.PathValue("id"))
	if errors.Is(err, db.ErrNotFound) || (err == nil && o.UserID != u.ID) {
		fail(w, http.StatusNotFound, "Заказ не найден.")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	switch o.Status {
	case "pending_approval", "rejected", "error":
	default:
		fail(w, http.StatusForbidden, "Заказ уже одобрен админом — удалить может только админ.")
		return
	}
	if err := s.store.DeleteOrder(r.Context(), o.ID); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	s.removeOrderFiles(o.ID)
	writeJSON(w, http.StatusOK, map[string]bool{"deleted": true})
}

func (s *Server) adminOrders(w http.ResponseWriter, r *http.Request) {
	if _, ok := s.requireAdmin(w, r); !ok {
		return
	}
	list, err := s.store.AllOrders(r.Context())
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, o := range list {
		out = append(out, orderDTO(o))
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) adminDeleteOrder(w http.ResponseWriter, r *http.Request) {
	if _, ok := s.requireAdmin(w, r); !ok {
		return
	}
	id := r.PathValue("id")
	if _, err := s.store.OrderByID(r.Context(), id); errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Заказ не найден.")
		return
	}
	if err := s.store.DeleteOrder(r.Context(), id); err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	s.removeOrderFiles(id)
	writeJSON(w, http.StatusOK, map[string]bool{"deleted": true})
}

// adminWebcopy — вручную поставить сборку браузерной копии в очередь.
func (s *Server) adminWebcopy(w http.ResponseWriter, r *http.Request) {
	if _, ok := s.requireAdmin(w, r); !ok {
		return
	}
	o, err := s.store.OrderByID(r.Context(), r.PathValue("id"))
	if errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Заказ не найден.")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	for _, f := range s.orderFiles(o) {
		_ = s.store.EnqueueJob(r.Context(), "webcopy", o.ID, f.Rel, f.Episode)
		if s.cfg.HLSEnabled {
			_ = s.store.EnqueueJob(r.Context(), "hls", o.ID, f.Rel, f.Episode)
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"started": true, "note": "копия собирается в фоне, статус — в mediaInfo заказа",
	})
}

// removeOrderFiles удаляет папку заказа (файлы и артефакты).
func (s *Server) removeOrderFiles(orderID string) {
	dir := filepath.Join(s.cfg.StreamsDir, filepath.Base(orderID))
	if strings.HasPrefix(dir, filepath.Clean(s.cfg.StreamsDir)+string(os.PathSeparator)) {
		_ = os.RemoveAll(dir)
	}
	_ = os.RemoveAll(filepath.Join(s.cfg.MediaDir, "orders", filepath.Base(orderID)))
}

// adminUpload — админ грузит свой zip с видео на тайтл (без торрента).
func (s *Server) adminUpload(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireAdmin(w, r)
	if !ok {
		return
	}
	titleID := strings.TrimSpace(r.URL.Query().Get("title_id"))
	if titleID == "" {
		fail(w, http.StatusUnprocessableEntity, "Нужен параметр ?title_id=")
		return
	}
	title, err := s.store.TitleByID(r.Context(), titleID)
	if errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Тайтл не найден")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}

	const maxUpload = 50 << 20
	if err := r.ParseMultipartForm(maxUpload); err != nil {
		fail(w, http.StatusRequestEntityTooLarge, "Архив больше 50 МБ")
		return
	}
	file, _, err := r.FormFile("archive")
	if err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается multipart-поле archive")
		return
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, maxUpload+1))
	if err != nil || len(raw) == 0 {
		fail(w, http.StatusBadRequest, "Пустой файл")
		return
	}
	if len(raw) > maxUpload {
		fail(w, http.StatusRequestEntityTooLarge, "Архив больше 50 МБ")
		return
	}

	oid, err := passwd.RandomToken("d-", 8)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать заказ")
		return
	}
	work := filepath.Join(s.cfg.StreamsDir, oid)
	if err := os.MkdirAll(work, 0o755); err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать папку заказа")
		return
	}
	if err := unzipTo(raw, work); err != nil {
		_ = os.RemoveAll(work)
		fail(w, http.StatusBadRequest, "Архив не распознан (ожидался .zip)")
		return
	}

	videos := videoFiles(work)
	if len(videos) == 0 {
		_ = os.RemoveAll(work)
		fail(w, http.StatusBadRequest, "В архиве нет видео-файлов (.mp4/.mkv/…)")
		return
	}
	first := videos[0]
	// mkv → mp4 remux: Chromium не открывает Matroska в <video>.
	if strings.EqualFold(filepath.Ext(first), ".mkv") {
		if mp4, err := media.RemuxMp4(r.Context(), s.paths, first); err == nil {
			first = mp4
			_ = os.Remove(videos[0])
			videos[0] = mp4
		}
	}

	files := make([]fileInfo, 0, len(videos))
	for i, p := range videos {
		rel, _ := filepath.Rel(s.cfg.StreamsDir, p)
		st, _ := os.Stat(p)
		size := int64(0)
		if st != nil {
			size = st.Size()
		}
		files = append(files, fileInfo{
			Name: filepath.Base(p), Size: size, Rel: filepath.ToSlash(rel),
			Episode: episodeOf(filepath.Base(p), i+1), Label: "Серия " + strconv.Itoa(i+1),
		})
	}

	preview, _ := media.EnsureOrderPreview(r.Context(), s.paths, first)
	relPreview := ""
	if preview != "" {
		relPreview, _ = filepath.Rel(s.cfg.StreamsDir, preview)
		relPreview = filepath.ToSlash(relPreview)
	}
	st, _ := os.Stat(first)
	size := int64(0)
	if st != nil {
		size = st.Size()
	}

	episode := 1
	if len(files) > 0 && files[0].Episode > 0 {
		episode = files[0].Episode
	}
	if err := s.store.CreateOrder(r.Context(), &db.OrderInput{
		ID: oid, UserID: u.ID, TitleID: title.ID, Title: title.Title, Episode: episode,
		Source: "upload", Status: "ready", Progress: floatPtr(1),
		FilePath: strPtrV(first), FileSize: ptrInt64(size), Preview: strPtrV(relPreview),
		FilesRaw: strPtrV(mustJSON(files)),
	}); err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось сохранить заказ")
		return
	}
	s.scheduleMediaJobs(r.Context(), oid, files)
	o, _ := s.store.OrderByID(r.Context(), oid)
	if o == nil {
		writeJSON(w, http.StatusOK, map[string]any{"order": nil})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"order": orderDTO(*o)})
}

type fileInfo struct {
	Name    string `json:"name"`
	Size    int64  `json:"size"`
	Rel     string `json:"rel"`
	Season  int    `json:"season,omitempty"`
	Episode int    `json:"episode"`
	Label   string `json:"label,omitempty"`
}

func mustJSON(v any) string {
	b, err := json.Marshal(v)
	if err != nil {
		return "[]"
	}
	return string(b)
}

func floatPtr(v float64) *float64 { return &v }
func ptrInt64(v int64) *int64     { return &v }
func strPtrV(v string) *string    { return &v }

// unzipTo распаковывает архив с защитой от zip-slip.
func unzipTo(raw []byte, dst string) error {
	zr, err := zip.NewReader(bytes.NewReader(raw), int64(len(raw)))
	if err != nil {
		return err
	}
	base := filepath.Clean(dst) + string(os.PathSeparator)
	for _, f := range zr.File {
		target := filepath.Join(dst, f.Name)
		if !strings.HasPrefix(filepath.Clean(target), base) {
			continue
		}
		if f.FileInfo().IsDir() {
			_ = os.MkdirAll(target, 0o755)
			continue
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return err
		}
		rc, err := f.Open()
		if err != nil {
			return err
		}
		out, err := os.Create(target)
		if err != nil {
			rc.Close()
			return err
		}
		_, err = io.Copy(out, rc)
		rc.Close()
		out.Close()
		if err != nil {
			return err
		}
	}
	return nil
}

var videoExt = map[string]bool{".mp4": true, ".mkv": true, ".avi": true, ".mov": true,
	".webm": true, ".m4v": true, ".mpg": true, ".ts": true, ".flv": true}

// videoFiles — видео в папке заказа, крупные первыми (главный файл — фильм).
func videoFiles(dir string) []string {
	var out []string
	_ = filepath.WalkDir(dir, func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if videoExt[strings.ToLower(filepath.Ext(path))] {
			out = append(out, path)
		}
		return nil
	})
	sort.Slice(out, func(i, j int) bool {
		a, _ := os.Stat(out[i])
		b, _ := os.Stat(out[j])
		if a == nil || b == nil {
			return out[i] < out[j]
		}
		return a.Size() > b.Size()
	})
	return out
}

// episodeOf вытаскивает номер серии из имени файла (S01E03 / 3 серия / - 03).
func episodeOf(name string, fallback int) int {
	low := strings.ToLower(name)
	if i := strings.Index(low, "e"); i > 0 && i+1 < len(low) {
		j := i + 1
		for j < len(low) && low[j] >= '0' && low[j] <= '9' {
			j++
		}
		if j > i+1 {
			if n, err := strconv.Atoi(low[i+1 : j]); err == nil && n > 0 && n < 1000 {
				return n
			}
		}
	}
	// Последнее число в имени — частая схема «Кухня - 03».
	end := len(low)
	for end > 0 && !(low[end-1] >= '0' && low[end-1] <= '9') {
		end--
	}
	start := end
	for start > 0 && low[start-1] >= '0' && low[start-1] <= '9' {
		start--
	}
	if start < end {
		if n, err := strconv.Atoi(low[start:end]); err == nil && n > 0 && n < 1000 {
			return n
		}
	}
	return fallback
}

// orderFiles — файлы заказа с полными путями (files_json или основной файл).
func (s *Server) orderFiles(o *db.Order) []fileInfo {
	var files []fileInfo
	if len(o.Files) > 0 {
		if err := json.Unmarshal(o.Files, &files); err != nil {
			files = nil
		}
	}
	for i := range files {
		if files[i].Rel != "" {
			files[i].Rel = filepath.Join(s.cfg.StreamsDir, filepath.FromSlash(files[i].Rel))
		}
		files[i].Name = filepath.Base(files[i].Rel)
	}
	if len(files) == 0 && o.FilePath != "" {
		files = []fileInfo{{Name: filepath.Base(o.FilePath), Rel: o.FilePath, Episode: o.Episode}}
	}
	return files
}

// scheduleMediaJobs ставит в очередь превью/HLS/веб-копию для файлов заказа.
// Задачи планируются по кодекам: HLS — только для несовместимого видео, AAC-
// копия — только для несовместимого звука (иначе ffmpeg перекодирует всё).
func (s *Server) scheduleMediaJobs(ctx context.Context, orderID string, files []fileInfo) {
	for _, f := range files {
		if f.Rel == "" {
			continue
		}
		full := f.Rel
		if !filepath.IsAbs(full) {
			full = filepath.Join(s.cfg.StreamsDir, filepath.FromSlash(f.Rel))
		}
		_ = s.store.EnqueueJob(ctx, "preview", orderID, full, f.Episode)
		if media.NeedWebCopy(ctx, s.paths, full) {
			_ = s.store.EnqueueJob(ctx, "webcopy", orderID, full, f.Episode)
		}
		if s.cfg.HLSEnabled && media.NeedHLS(ctx, s.paths, full) {
			_ = s.store.EnqueueJob(ctx, "hls", orderID, full, f.Episode)
		}
	}
}
