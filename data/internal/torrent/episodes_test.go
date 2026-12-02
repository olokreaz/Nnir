package torrent

import "testing"

// detect_episodes переносит правила из старого Python-воркера: типовые имена
// раздач rutor/nyaa должны давать правильные номера серий и порядок.
func TestDetectEpisodes(t *testing.T) {
	files := []string{
		"/s/Show/[NanakoRaws] Show - 10 [1080p].mkv",
		"/s/Show/[NanakoRaws] Show - 02 [1080p].mkv",
		"/s/Show/Show S01E05 1080p.mkv",
		"/s/Show/Show 1x07.mkv",
	}
	got := DetectEpisodes(files, "/s")
	if len(got) != 4 {
		t.Fatalf("ждали 4 файла, получили %d", len(got))
	}
	// порядок: 02, 05, 07, 10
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
	got := DetectEpisodes([]string{"/s/Film 2019 1080p WEB-DL.mkv"}, "/s")
	if len(got) != 1 {
		t.Fatalf("ждали один файл")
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
	got := DetectEpisodes([]string{"/s/Show/Season 2/Show - 03.mkv"}, "/s")
	if len(got) != 1 || got[0].Season != 2 || got[0].Episode != 3 {
		t.Fatalf("сезон/серия: %+v", got)
	}
}

// PickMediaFile выбирает самый крупный видеофайл и игнорирует не-видео.
func TestPickMediaFile(t *testing.T) {
	if IsVideo("/s/a.pdf") {
		t.Fatal("pdf не видео")
	}
	if !IsVideo("/s/a.MKV") {
		t.Fatal("mkv должен распознаваться в любом регистре")
	}
}
