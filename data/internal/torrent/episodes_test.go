package torrent

import (
	"os"
	"path/filepath"
	"testing"
)

// makeTree создаёт временное дерево файлов: DetectEpisodes смотрит на реальные
// пути (после remux mkv→mp4 оригинал исчезает, и в заказ не должно попадать
// то, чего нет на диске).
func makeTree(t *testing.T, rels ...string) string {
	t.Helper()
	root := t.TempDir()
	for _, rel := range rels {
		full := filepath.Join(root, rel)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

// Типичные имена раздач rutor/nyaa должны давать правильные номера серий и порядок.
func TestDetectEpisodes(t *testing.T) {
	rels := []string{
		"Show/[NanakoRaws] Show - 10 [1080p].mkv",
		"Show/[NanakoRaws] Show - 02 [1080p].mkv",
		"Show/Show S01E05 1080p.mkv",
		"Show/Show 1x07.mkv",
	}
	root := makeTree(t, rels...)
	files := make([]string, 0, len(rels))
	for _, rel := range rels {
		files = append(files, filepath.Join(root, rel))
	}

	got := DetectEpisodes(files, root)
	if len(got) != 4 {
		t.Fatalf("ждали 4 файла, получили %d", len(got))
	}
	want := []int{2, 5, 7, 10}
	for i, wantEp := range want {
		if got[i].Episode != wantEp {
			t.Fatalf("место %d: серия %d, ждали %d (%s)", i, got[i].Episode, wantEp, got[i].Name)
		}
	}
	if got[1].Season != 1 || got[1].Label != "S01E05" {
		t.Fatalf("метка серии: season=%d label=%q", got[1].Season, got[1].Label)
	}
	if got[0].Rel != "Show/[NanakoRaws] Show - 02 [1080p].mkv" {
		t.Fatalf("относительный путь: %q", got[0].Rel)
	}
}

// Год в имени не должен считаться серией, а «1080p» — номером.
func TestDetectEpisodesIgnoresYearAndQuality(t *testing.T) {
	root := makeTree(t, "Film 2019 1080p WEB-DL.mkv")
	got := DetectEpisodes([]string{filepath.Join(root, "Film 2019 1080p WEB-DL.mkv")}, root)
	if len(got) != 1 {
		t.Fatalf("ждали один файл, получили %d", len(got))
	}
	if got[0].Episode != 0 {
		t.Fatalf("год/качество приняты за серию: %d", got[0].Episode)
	}
	if got[0].Label != "Film 2019 1080p WEB-DL.mkv" {
		t.Fatalf("метка должна остаться именем файла: %q", got[0].Label)
	}
}

// Сезон берётся из папки «Season 2».
func TestDetectEpisodesSeasonFromFolder(t *testing.T) {
	root := makeTree(t, "Show/Season 2/Show - 03.mkv")
	got := DetectEpisodes([]string{filepath.Join(root, "Show/Season 2/Show - 03.mkv")}, root)
	if len(got) != 1 || got[0].Season != 2 || got[0].Episode != 3 {
		t.Fatalf("сезон/серия: %+v", got)
	}
}

// Удалённый после remux файл не попадает в заказ: иначе плеер ищет пустоту.
func TestDetectEpisodesSkipsMissing(t *testing.T) {
	root := makeTree(t, "Show/Show - 01.mp4")
	pass := []string{
		filepath.Join(root, "Show/Show - 01.mp4"),
		filepath.Join(root, "Show/Show - 01.mkv"), // такого файла нет
	}
	got := DetectEpisodes(pass, root)
	if len(got) != 1 {
		t.Fatalf("ждали только существующий файл, получили %+v", got)
	}
	if got[0].Name != "Show - 01.mp4" {
		t.Fatalf("взяли не тот файл: %s", got[0].Name)
	}
}

// IsVideo: mkv распознаётся в любом регистре, pdf — нет.
func TestPickMediaFile(t *testing.T) {
	if IsVideo("/s/a.pdf") {
		t.Fatal("pdf не видео")
	}
	if !IsVideo("/s/a.MKV") {
		t.Fatal("mkv должен распознаваться в любом регистре")
	}
}
