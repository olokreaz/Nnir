package api

import (
	"errors"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/media"
)

var mediaExt = map[string]string{
	".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
	".webm": "video/webm", ".avi": "video/x-msvideo", ".mov": "video/quicktime",
	".ts": "video/mp2t", ".mpg": "video/mpeg", ".flv": "video/x-flv",
	".m3u8": "application/vnd.apple.mpegurl",
}

// orderRouteID срезает расширение у id: плееру (VidStack) нужен суффикс в URL,
// чтобы определить тип медиа, а id заказа — без него.
func orderRouteID(raw string) string {
	ext := strings.ToLower(filepath.Ext(raw))
	if _, ok := mediaExt[ext]; ok {
		return strings.TrimSuffix(raw, filepath.Ext(raw))
	}
	return raw
}

// insideStreams проверяет, что путь не выходит за корень скачанных файлов.
func (s *Server) insideStreams(path string) (string, bool) {
	root := filepath.Clean(s.cfg.StreamsDir) + string(os.PathSeparator)
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", false
	}
	abs = filepath.Clean(abs)
	if !strings.HasPrefix(abs, root) {
		return "", false
	}
	return abs, true
}

// orderFilePath выбирает файл заказа для серии. Сначала точное совпадение по
// номеру серии в files, потом первый файл списка; o.FilePath — только запасной
// вариант. Раньше для серии 1 всегда брался o.FilePath, а воркер кладёт туда
// remux-копию одной из серий (у сериалов — случайной): плеер открывал «E01»,
// а внутри играла шестая серия, и весь список казался сдвинутым.
func (s *Server) orderFilePath(o *db.Order, episode int) (string, error) {
	var files []fileInfo
	if len(o.Files) > 0 {
		_ = unmarshalJSON(o.Files, &files)
	}
	path := ""
	if idx := pickFileIndex(files, episode); idx >= 0 {
		cand := filepath.Join(s.cfg.StreamsDir, filepath.FromSlash(files[idx].Rel))
		if _, err := os.Stat(cand); err == nil {
			path = cand
		}
	}
	if path == "" {
		path = o.FilePath
	}
	// Путь мог устареть (remux mkv→mp4 удалил оригинал) — пробуем то же имя с
	// другим контейнером и первый живой файл заказа, прежде чем отдавать 404.
	if path != "" {
		if _, err := os.Stat(path); err != nil {
			alt := ""
			switch strings.ToLower(filepath.Ext(path)) {
			case ".mkv":
				alt = strings.TrimSuffix(path, filepath.Ext(path)) + ".mp4"
			case ".mp4":
				alt = strings.TrimSuffix(path, filepath.Ext(path)) + ".mkv"
			}
			if alt != "" {
				if _, err := os.Stat(alt); err == nil {
					path = alt
				}
			}
			if _, err := os.Stat(path); err != nil {
				for _, f := range files {
					cand := filepath.Join(s.cfg.StreamsDir, filepath.FromSlash(f.Rel))
					if _, err := os.Stat(cand); err == nil {
						path = cand
						break
					}
				}
			}
		}
	}
	if path == "" {
		return "", os.ErrNotExist
	}
	abs, ok := s.insideStreams(path)
	if !ok {
		return "", os.ErrPermission
	}
	if _, err := os.Stat(abs); err != nil {
		return "", err
	}
	return abs, nil
}

// stream — файл серии с поддержкой Range. Если рядом лежит браузерная копия
// (AAC), отдаём её: оригинал с AC-3/DTS плеер не откроет.
func (s *Server) stream(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, true)
	if !ok {
		return
	}
	id := orderRouteID(r.PathValue("id"))
	o, err := s.tasks.OrderByID(r.Context(), id)
	if errors.Is(err, db.ErrNotFound) || (err == nil && o.UserID != u.ID) || (err == nil && o.Status != "ready") {
		fail(w, http.StatusNotFound, "Заказ не найден")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if o.FilePath == "" {
		fail(w, http.StatusConflict, "Файл ещё не готов")
		return
	}
	ep := atoiDefault(r.URL.Query().Get("episode"), 0)
	path, err := s.orderFilePath(o, ep)
	if err != nil {
		fail(w, http.StatusNotFound, "Серия не найдена")
		return
	}

	webCopy := media.WebCopyPath(path)
	if st, err := os.Stat(webCopy); err == nil && st.Size() > 1<<20 {
		path = webCopy
	}

	f, err := os.Open(path)
	if err != nil {
		fail(w, http.StatusNotFound, "Файл пропал с диска")
		return
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось прочитать файл")
		return
	}

	ctype := mediaExt[strings.ToLower(filepath.Ext(path))]
	if ctype == "" {
		ctype = "video/mp4"
	}
	w.Header().Set("Content-Type", ctype)
	w.Header().Set("Cache-Control", "private, max-age=0")
	// ServeContent сам разбирает Range/If-Range/HEAD и отдаёт 206/416.
	http.ServeContent(w, r, filepath.Base(path), st.ModTime(), f)
}

// preview — постер-кадр заказа (карточка в «Недавних»).
func (s *Server) preview(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, true)
	if !ok {
		return
	}
	o := s.orderByIDOwner(w, r, u, orderRouteID(r.PathValue("id")))
	if o == nil {
		return
	}
	if o.Preview == "" {
		fail(w, http.StatusNotFound, "Нет превью")
		return
	}
	path := filepath.Join(s.cfg.StreamsDir, filepath.FromSlash(o.Preview))
	if _, ok := s.insideStreams(path); !ok {
		fail(w, http.StatusNotFound, "Нет превью")
		return
	}
	if _, err := os.Stat(path); err != nil {
		fail(w, http.StatusNotFound, "Нет превью")
		return
	}
	w.Header().Set("Content-Type", "image/jpeg")
	// no-store: превью привязано к файлу серии, а сама привязка может
	// поменяться (заменили файл, поправили разбор серий). Проверять по
	// Last-Modified тут опасно: у старого кадра серии время может быть новее,
	// сервер ответит 304 — и в браузере навсегда останется чужая картинка.
	w.Header().Set("Cache-Control", "private, no-store")
	http.ServeFile(w, r, path)
}

// episodePreview — кадр конкретной серии; генерируется лениво ffmpeg-ом.
func (s *Server) episodePreview(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, true)
	if !ok {
		return
	}
	o := s.orderByIDOwner(w, r, u, orderRouteID(r.PathValue("id")))
	if o == nil {
		return
	}
	ep := atoiDefault(r.URL.Query().Get("episode"), 0)
	source, err := s.orderFilePath(o, ep)
	if err != nil {
		fail(w, http.StatusNotFound, "Файл серии не найден")
		return
	}
	preview, err := media.EnsurePreview(r.Context(), s.paths, source)
	if err != nil || preview == "" {
		fail(w, http.StatusNotFound, "Нет превью серии")
		return
	}
	w.Header().Set("Content-Type", "image/jpeg")
	w.Header().Set("Cache-Control", "private, no-store")
	http.ServeFile(w, r, preview)
}

func (s *Server) orderByIDOwner(w http.ResponseWriter, r *http.Request, u *db.User, id string) *db.Order {
	o, err := s.tasks.OrderByID(r.Context(), id)
	if errors.Is(err, db.ErrNotFound) || (err == nil && o.UserID != u.ID) || (err == nil && o.Status != "ready") {
		fail(w, http.StatusNotFound, "Заказ не найден")
		return nil
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return nil
	}
	return o
}

// chaptersJSON — главы файла (чипы под плеером).
func (s *Server) chaptersJSON(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, true)
	if !ok {
		return
	}
	o := s.orderByIDOwner(w, r, u, orderRouteID(r.PathValue("id")))
	if o == nil {
		return
	}
	path, err := s.orderFilePath(o, atoiDefault(r.URL.Query().Get("episode"), 0))
	if err != nil {
		fail(w, http.StatusNotFound, "Файл пропал с диска")
		return
	}
	list, _ := media.Chapters(r.Context(), s.cfg.FFprobePath, path)
	writeJSON(w, http.StatusOK, list)
}

// chaptersVTT — те же главы как WebVTT для <track kind="chapters">.
func (s *Server) chaptersVTT(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, true)
	if !ok {
		return
	}
	o := s.orderByIDOwner(w, r, u, orderRouteID(r.PathValue("id")))
	if o == nil {
		return
	}
	path, err := s.orderFilePath(o, atoiDefault(r.URL.Query().Get("episode"), 0))
	if err != nil {
		fail(w, http.StatusNotFound, "Файл пропал с диска")
		return
	}
	list, _ := media.Chapters(r.Context(), s.cfg.FFprobePath, path)
	w.Header().Set("Content-Type", "text/vtt; charset=utf-8")
	w.Header().Set("Cache-Control", "private, no-cache")
	_, _ = w.Write([]byte(media.ChaptersVTT(list)))
}

// hlsFile — плейлист и сегменты HLS: /api/stream/{id}/hls/{ep}/{file}.
func (s *Server) hlsFile(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, true)
	if !ok {
		return
	}
	o := s.orderByIDOwner(w, r, u, orderRouteID(r.PathValue("id")))
	if o == nil {
		return
	}
	ep := atoiDefault(r.PathValue("ep"), 1)
	name, ok := hlsRelPath(r.PathValue("file"))
	if !ok {
		fail(w, http.StatusNotFound, "Файл не найден")
		return
	}
	// HLS лежит рядом с видеофайлом серии: <папка заказа>/hls/<ep>/.
	source, err := s.orderFilePath(o, ep)
	if err != nil {
		fail(w, http.StatusNotFound, "HLS ещё не собран")
		return
	}
	path := filepath.Join(filepath.Dir(source), "hls", strconv.Itoa(ep), filepath.FromSlash(name))
	if _, ok := s.insideStreams(path); !ok {
		fail(w, http.StatusNotFound, "Файл не найден")
		return
	}
	if _, err := os.Stat(path); err != nil {
		fail(w, http.StatusNotFound, "HLS ещё не собран")
		return
	}
	if strings.HasSuffix(name, ".m3u8") {
		raw, err := os.ReadFile(path)
		if err != nil {
			fail(w, http.StatusNotFound, "HLS ещё не собран")
			return
		}
		// Токен пришёл в query — его нужно протащить в ссылки на сегменты
		// (и в EXT-X-MEDIA мастер-плейлиста), иначе hls.js запросит их без
		// авторизации и получит 401. С cookie сессией переписывать нечего.
		if token := strings.TrimSpace(r.URL.Query().Get("token")); token != "" {
			raw = rewritePlaylist(raw, token)
		}
		w.Header().Set("Content-Type", "application/vnd.apple.mpegurl")
		w.Header().Set("Cache-Control", "private, max-age=60")
		_, _ = w.Write(raw)
		return
	}
	switch strings.ToLower(filepath.Ext(name)) {
	case ".ts":
		w.Header().Set("Content-Type", "video/mp2t")
	case ".mp4", ".m4s":
		w.Header().Set("Content-Type", "video/mp4")
	default:
		w.Header().Set("Content-Type", "application/octet-stream")
	}
	w.Header().Set("Cache-Control", "private, max-age=300")
	http.ServeFile(w, r, path)
}

// hlsRelPath проверяет путь внутри папки HLS: «index.m3u8», «master.m3u8»,
// «seg_00001.ts», «init.mp4» или то же в подпапке варианта («0/index.m3u8»).
// Всё остальное — 404: имена и папки приходят из URL, доверять им нельзя.
func hlsRelPath(raw string) (string, bool) {
	if raw == "" || strings.Contains(raw, "..") || strings.Contains(raw, "\\") {
		return "", false
	}
	rel := strings.TrimPrefix(path.Clean("/"+raw), "/")
	if rel == "" || rel == "." {
		return "", false
	}
	parts := strings.Split(rel, "/")
	last := parts[len(parts)-1]
	allowed := last == "index.m3u8" || last == "master.m3u8" || last == "init.mp4" ||
		(strings.HasPrefix(last, "seg_") &&
			(strings.HasSuffix(last, ".ts") || strings.HasSuffix(last, ".m4s")))
	if !allowed {
		return "", false
	}
	if len(parts) == 1 {
		return rel, true
	}
	if len(parts) == 2 {
		if _, err := strconv.Atoi(parts[0]); err == nil {
			return rel, true
		}
	}
	return "", false
}

// rewritePlaylist добавляет ?token=... к ссылкам на сегменты (и к EXT-X-MAP),
// чтобы hls.js мог забрать их без Bearer-заголовка.
func rewritePlaylist(raw []byte, token string) []byte {
	suffix := "?token=" + url.QueryEscape(token)
	lines := strings.Split(string(raw), "\n")
	for i, line := range lines {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#EXT-X-KEY") ||
			strings.HasPrefix(trimmed, "#EXT-X-MAP") || strings.HasPrefix(trimmed, "#EXT-X-MEDIA") {
			// URI внутри тега тоже нужен с токеном: ключ шифрования, init-сегмент
			// или аудиогруппа мастер-плейлиста (EXT-X-MEDIA).
			if idx := strings.Index(trimmed, "URI=\""); idx >= 0 {
				rest := trimmed[idx+5:]
				if end := strings.Index(rest, "\""); end >= 0 {
					uri := rest[:end]
					lines[i] = strings.Replace(line, uri, uri+suffix, 1)
					continue
				}
			}
			continue
		}
		if strings.HasPrefix(trimmed, "#") {
			continue
		}
		lines[i] = line + suffix
	}
	return []byte(strings.Join(lines, "\n"))
}

// pickFileIndex выбирает файл под номер серии: точное совпадение, иначе первый
// файл (для фильмов и для серий без номеров). -1 — файлов нет.
func pickFileIndex(files []fileInfo, episode int) int {
	if len(files) == 0 {
		return -1
	}
	if episode > 0 {
		for i, f := range files {
			if f.Episode == episode && f.Rel != "" {
				return i
			}
		}
	}
	for i, f := range files {
		if f.Rel != "" {
			return i
		}
	}
	return -1
}
