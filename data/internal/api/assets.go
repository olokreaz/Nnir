package api

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"

	"github.com/olokreaz/nnir/data/internal/db"
)

// servePoster — постеры каталога: /posters/<name> (legacy-путь из titles.poster).
func (s *Server) servePoster(w http.ResponseWriter, r *http.Request) {
	name := filepath.Base(r.PathValue("name"))
	if name == "." || name == string(os.PathSeparator) {
		fail(w, http.StatusNotFound, "Файл не найден")
		return
	}
	file := filepath.Join(s.cfg.MediaDir, "posters", name)
	w.Header().Set("Cache-Control", "public, max-age=604800")
	http.ServeFile(w, r, file)
}

// serveMedia — артефакты: /media/<kind>/<owner>/<key>.<ext>.
func (s *Server) serveMedia(w http.ResponseWriter, r *http.Request) {
	rel := path.Clean("/" + r.PathValue("path"))
	if strings.Contains(rel, "..") {
		fail(w, http.StatusNotFound, "Файл не найден")
		return
	}
	root := filepath.Clean(s.cfg.MediaDir)
	file := filepath.Join(root, filepath.FromSlash(strings.TrimPrefix(rel, "/")))
	if !strings.HasPrefix(file, root+string(os.PathSeparator)) {
		fail(w, http.StatusNotFound, "Файл не найден")
		return
	}
	if st, err := os.Stat(file); err != nil || st.IsDir() {
		fail(w, http.StatusNotFound, "Файл не найден")
		return
	}
	w.Header().Set("Cache-Control", "public, max-age=604800")
	http.ServeFile(w, r, file)
}

type fetchAssetIn struct {
	URL   string `json:"url"`
	Kind  string `json:"kind"`  // poster | backdrop | still | thumb
	Owner string `json:"owner"` // title:<id> | ext:<imdb>
	Key   string `json:"key"`   // cover | 1 | 2 …
}

// iFetchAsset — data сам скачивает картинку (постер/фон/кадр) и хранит у себя.
// Возвращает путь, который «мозг» кладёт в title.poster / stills.
func (s *Server) iFetchAsset(w http.ResponseWriter, r *http.Request) {
	var in fetchAssetIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: url, kind, owner, key")
		return
	}
	if !strings.HasPrefix(in.URL, "http://") && !strings.HasPrefix(in.URL, "https://") {
		fail(w, http.StatusUnprocessableEntity, "url должен начинаться с http(s)://")
		return
	}
	switch in.Kind {
	case "poster", "backdrop", "still", "thumb":
	default:
		fail(w, http.StatusUnprocessableEntity, "kind: poster|backdrop|still|thumb")
		return
	}
	owner := sanitizeSegment(in.Owner)
	key := sanitizeSegment(in.Key)
	if owner == "" || key == "" {
		fail(w, http.StatusUnprocessableEntity, "owner и key обязательны")
		return
	}

	client := &http.Client{Timeout: 60 * time.Second}
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, in.URL, nil)
	if err != nil {
		fail(w, http.StatusBadRequest, "Некорректный url")
		return
	}
	req.Header.Set("User-Agent", "NNIR/0.2 (student project)")
	resp, err := client.Do(req)
	if err != nil {
		fail(w, http.StatusBadGateway, "Не удалось скачать картинку")
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		fail(w, http.StatusBadGateway, fmt.Sprintf("Источник вернул %d", resp.StatusCode))
		return
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 20<<20))
	if err != nil || len(raw) == 0 {
		fail(w, http.StatusBadGateway, "Пустой ответ источника")
		return
	}

	ext := assetExt(in.URL, resp.Header.Get("Content-Type"))
	sum := sha256.Sum256(raw)
	sha := hex.EncodeToString(sum[:])

	relDir := filepath.Join(in.Kind, owner)
	name := key + ext
	rel := filepath.ToSlash(filepath.Join(relDir, name))
	full := filepath.Join(s.cfg.MediaDir, relDir, name)
	if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось сохранить файл")
		return
	}
	// Один и тот же файл по разным адресам — не качаем дважды.
	reused := false
	if prev, err := s.assets.ArtifactBySHA(r.Context(), sha); err == nil && prev.Path != rel {
		if _, statErr := os.Stat(filepath.Join(s.cfg.MediaDir, filepath.FromSlash(prev.Path))); statErr == nil {
			rel = prev.Path
			full = filepath.Join(s.cfg.MediaDir, filepath.FromSlash(prev.Path))
			name = filepath.Base(prev.Path)
			reused = true
		}
	}
	if !reused {
		if err := os.WriteFile(full, raw, 0o644); err != nil {
			fail(w, http.StatusInternalServerError, "Не удалось сохранить файл")
			return
		}
	}
	art := &db.Artifact{
		ID: in.Kind + ":" + in.Owner + ":" + in.Key, Kind: in.Kind, Owner: in.Owner, Key: in.Key,
		Path: rel, Mime: contentTypeOf(raw, ext), Bytes: int64(len(raw)), SHA256: sha, SourceURL: in.URL,
	}
	if err := s.assets.PutArtifact(r.Context(), art); err != nil {
		s.log.Error("artifact", "err", err)
		fail(w, http.StatusInternalServerError, "Не удалось записать артефакт")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"url": "/media/" + rel, "bytes": len(raw), "sha256": sha, "reused": reused,
	})
}

func assetExt(rawURL, ctype string) string {
	if u, err := url.Parse(rawURL); err == nil {
		switch strings.ToLower(path.Ext(u.Path)) {
		case ".jpg", ".jpeg":
			return ".jpg"
		case ".png":
			return ".png"
		case ".webp":
			return ".webp"
		}
	}
	switch {
	case strings.Contains(ctype, "png"):
		return ".png"
	case strings.Contains(ctype, "webp"):
		return ".webp"
	}
	return ".jpg"
}

func contentTypeOf(raw []byte, ext string) string {
	switch ext {
	case ".png":
		return "image/png"
	case ".webp":
		return "image/webp"
	}
	if len(raw) > 3 && raw[0] == 0xFF && raw[1] == 0xD8 {
		return "image/jpeg"
	}
	return "application/octet-stream"
}

// sanitizeSegment оставляет в имени только безопасные символы.
func sanitizeSegment(v string) string {
	v = strings.TrimSpace(v)
	var b strings.Builder
	for _, ch := range v {
		switch {
		case ch >= 'a' && ch <= 'z', ch >= 'A' && ch <= 'Z', ch >= '0' && ch <= '9':
			b.WriteRune(ch)
		case ch == '-' || ch == '_' || ch == '.':
			b.WriteRune(ch)
		case ch == ':':
			b.WriteRune('-')
		}
	}
	out := strings.Trim(b.String(), ".-")
	if len(out) > 80 {
		out = out[:80]
	}
	return out
}

var errAssetNotFound = errors.New("артефакт не найден")
