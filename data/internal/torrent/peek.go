package torrent

import (
	"context"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"sort"
	"time"
)

// PeekResult — содержимое раздачи без скачивания данных.
type PeekResult struct {
	Name       string     `json:"name"`
	Files      []PeekFile `json:"files"`
	TotalBytes int64      `json:"totalBytes"`
}

type PeekFile struct {
	Path string `json:"path"`
	Size int64  `json:"size"`
}

// Peek качает только метаданные магнита (десятки КБ), разбирает .torrent и
// сразу убирает за собой: диск не должен оставаться тронутым.
func (r *RPC) Peek(ctx context.Context, magnet, streamsDir string, timeout time.Duration) (*PeekResult, error) {
	if magnet == "" {
		return nil, fmt.Errorf("Некорректная magnet-ссылка")
	}
	work := filepath.Join(streamsDir, "_peek")
	if err := os.MkdirAll(work, 0o755); err != nil {
		return nil, err
	}
	defer cleanDir(work) // peek не оставляет мусора

	gid, err := r.AddMetadataOnly(ctx, magnet, work)
	if err != nil {
		return nil, fmt.Errorf("aria2 недоступен: %w", err)
	}
	defer r.Remove(ctx, gid)

	deadline := time.Now().Add(timeout)
	var torrentFile string
	for time.Now().Before(deadline) {
		st, err := r.TellStatus(ctx, gid)
		if err == nil && st.Status == "complete" {
			if file := newestTorrent(work); file != "" {
				torrentFile = file
				break
			}
		}
		if err == nil && st.Status == "error" {
			break
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
		}
	}
	if torrentFile == "" {
		return nil, fmt.Errorf("Метаданные торрента не получены (нет сидов/трекеров) — попробуйте другую раздачу.")
	}
	raw, err := os.ReadFile(torrentFile)
	if err != nil {
		return nil, err
	}
	return ParseTorrent(raw)
}

func newestTorrent(dir string) string {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return ""
	}
	var best string
	var bestTime time.Time
	for _, e := range entries {
		if e.IsDir() || filepath.Ext(e.Name()) != ".torrent" {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		if info.ModTime().After(bestTime) {
			best, bestTime = filepath.Join(dir, e.Name()), info.ModTime()
		}
	}
	return best
}

func cleanDir(dir string) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, e := range entries {
		_ = os.RemoveAll(filepath.Join(dir, e.Name()))
	}
}

// ParseTorrent разбирает .torrent: имя раздачи, файлы и суммарный размер.
func ParseTorrent(raw []byte) (*PeekResult, error) {
	parsed, err := bdecode(raw, 0)
	if err != nil {
		return nil, fmt.Errorf("не удалось прочитать .torrent")
	}
	root, ok := parsed.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("не удалось прочитать .torrent")
	}
	info, _ := root["info"].(map[string]any)
	if info == nil {
		return nil, fmt.Errorf("не удалось прочитать .torrent")
	}
	main := decodeName(info["name"])
	res := &PeekResult{Name: main}
	if files, ok := info["files"].([]any); ok {
		for _, f := range files {
			entry, _ := f.(map[string]any)
			if entry == nil {
				continue
			}
			rel := ""
			if parts, ok := entry["path"].([]any); ok {
				for i, p := range parts {
					if i > 0 {
						rel += "/"
					}
					rel += decodeName(p)
				}
			}
			if rel == "" {
				rel = main
			}
			size := toInt(entry["length"])
			res.Files = append(res.Files, PeekFile{Path: rel, Size: size})
			res.TotalBytes += size
		}
	} else {
		size := toInt(info["length"])
		res.Files = []PeekFile{{Path: main, Size: size}}
		res.TotalBytes = size
	}
	sort.SliceStable(res.Files, func(i, j int) bool { return res.Files[i].Path < res.Files[j].Path })
	return res, nil
}

func decodeName(v any) string {
	switch t := v.(type) {
	case string:
		return path.Base(t)
	case []byte:
		return path.Base(string(t))
	}
	return ""
}

func toInt(v any) int64 {
	switch t := v.(type) {
	case int64:
		return t
	case int:
		return int64(t)
	}
	return 0
}

// ------------------------------- bencode ---------------------------------- //

// bdecode — минимальный декодер bencode (только то, что есть в .torrent).
func bdecode(data []byte, i int) (any, error) {
	v, _, err := bdecodeAdvance(data, i)
	return v, err
}

// bdecodeAdvance возвращает значение и позицию после него.
func bdecodeAdvance(data []byte, i int) (any, int, error) {
	switch c := data[i]; {
	case c == 'i':
		j := i + 1
		for j < len(data) && data[j] != 'e' {
			j++
		}
		if j >= len(data) {
			return nil, i, fmt.Errorf("benсode: нет конца числа")
		}
		var n int64
		if _, err := fmt.Sscanf(string(data[i+1:j]), "%d", &n); err != nil {
			return nil, i, err
		}
		return n, j + 1, nil
	case c == 'l':
		var out []any
		i++
		for i < len(data) && data[i] != 'e' {
			v, next, err := bdecodeAdvance(data, i)
			if err != nil {
				return nil, i, err
			}
			out = append(out, v)
			i = next
		}
		return out, i + 1, nil
	case c == 'd':
		out := map[string]any{}
		i++
		for i < len(data) && data[i] != 'e' {
			k, next, err := bdecodeAdvance(data, i)
			if err != nil {
				return nil, i, err
			}
			key, _ := k.(string)
			v, next2, err := bdecodeAdvance(data, next)
			if err != nil {
				return nil, i, err
			}
			out[key] = v
			i = next2
		}
		return out, i + 1, nil
	case c >= '0' && c <= '9':
		j := i
		for j < len(data) && data[j] != ':' {
			j++
		}
		if j >= len(data) {
			return nil, i, fmt.Errorf("benсode: нет длины строки")
		}
		var n int
		if _, err := fmt.Sscanf(string(data[i:j]), "%d", &n); err != nil {
			return nil, i, err
		}
		start := j + 1
		if start+n > len(data) {
			return nil, i, fmt.Errorf("benсode: строка короче длины")
		}
		return string(data[start : start+n]), start + n, nil
	}
	return nil, i, fmt.Errorf("benсode: неожиданный байт %q", data[i])
}
