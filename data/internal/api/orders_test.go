package api

import "testing"

// Серия выбирается по номеру, а не «первый файл»: раньше серия 1 всегда брала
// o.FilePath (remux-копию случайной серии), и плеер играл не то, что написано.
func TestPickFileIndex(t *testing.T) {
	files := []fileInfo{
		{Rel: "s1/01.mkv", Episode: 1},
		{Rel: "s1/02.mkv", Episode: 2},
		{Rel: "s1/06.mp4", Episode: 6},
	}
	cases := []struct {
		ep   int
		want int
	}{
		{1, 0},  // первая серия, а не remux-копия
		{2, 1},
		{6, 2},
		{99, 0}, // нет такой серии — отдаём первую
		{0, 0},  // номер не указан — первая
	}
	for _, c := range cases {
		if got := pickFileIndex(files, c.ep); got != c.want {
			t.Fatalf("episode=%d: индекс %d, ждали %d", c.ep, got, c.want)
		}
	}
	if got := pickFileIndex(nil, 1); got != -1 {
		t.Fatalf("пустой список: %d, ждали -1", got)
	}
	if got := pickFileIndex([]fileInfo{{Rel: "", Episode: 1}}, 1); got != -1 {
		t.Fatalf("файл без пути: %d, ждали -1", got)
	}
}
