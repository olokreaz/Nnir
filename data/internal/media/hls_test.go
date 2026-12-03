package media

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// Мультиозвучка: файл с двумя аудиодорожками должен превратиться в
// мастер-плейлист с двумя EXT-X-MEDIA, а не в один поток с первой дорожкой.
// Тест собирает настоящий файл через ffmpeg и потому пропускается без него.
func TestEnsureHLSMultiAudio(t *testing.T) {
	ffmpeg, err := exec.LookPath("ffmpeg")
	if err != nil {
		t.Skip("ffmpeg не установлен")
	}
	ffprobe, err := exec.LookPath("ffprobe")
	if err != nil {
		t.Skip("ffprobe не установлен")
	}
	dir := t.TempDir()
	src := filepath.Join(dir, "sample.mkv")
	gen := exec.Command(ffmpeg, "-y", "-v", "error",
		"-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=12",
		"-f", "lavfi", "-i", "sine=frequency=440:duration=12",
		"-f", "lavfi", "-i", "sine=frequency=880:duration=12",
		"-map", "0:v", "-map", "1:a", "-map", "2:a",
		"-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
		"-c:a", "aac", "-b:a", "96k",
		"-metadata:s:a:0", "language=rus", "-metadata:s:a:0", "title=Дубляж",
		"-metadata:s:a:1", "language=jpn", "-metadata:s:a:1", "title=Оригинал",
		"-shortest", src)
	if out, err := gen.CombinedOutput(); err != nil {
		t.Fatalf("не собрал тестовый файл: %v\n%s", err, out)
	}

	ctx := context.Background()
	paths := Paths{FFmpeg: ffmpeg, FFprobe: ffprobe, Streams: dir}
	info, err := Probe(ctx, ffprobe, src)
	if err != nil {
		t.Fatal(err)
	}
	if len(info.AudioTracks) != 2 {
		t.Fatalf("дорожек %d, ждали 2", len(info.AudioTracks))
	}
	if info.AudioTracks[0].Language != "rus" || info.AudioTracks[1].Language != "jpn" {
		t.Fatalf("языки дорожек: %+v", info.AudioTracks)
	}

	outDir := filepath.Join(dir, "order", "hls", "1")
	index, tracks, err := EnsureHLS(ctx, paths, src, outDir)
	if err != nil {
		t.Fatal(err)
	}
	if len(tracks) != 2 {
		t.Fatalf("EnsureHLS вернул %d дорожек", len(tracks))
	}
	if filepath.Base(index) != "master.m3u8" {
		t.Fatalf("плейлист %q, ждали master.m3u8", index)
	}
	master, err := os.ReadFile(index)
	if err != nil {
		t.Fatal(err)
	}
	text := string(master)
	if got := strings.Count(text, "#EXT-X-MEDIA:TYPE=AUDIO"); got != 2 {
		t.Fatalf("аудиогрупп в мастере: %d\n%s", got, text)
	}
	for _, want := range []string{`NAME="Дубляж`, `NAME="Оригинал`} {
		if !strings.Contains(text, want) {
			t.Fatalf("в мастере нет %s:\n%s", want, text)
		}
	}
	for _, want := range []string{`URI="1/index.m3u8"`, `URI="2/index.m3u8"`} {
		if !strings.Contains(text, want) {
			t.Fatalf("в мастере нет %s:\n%s", want, text)
		}
	}
	// Видео-вариант без своей звуковой дорожки ссылается на группу aud.
	if !strings.Contains(text, `AUDIO="aud"`) {
		t.Fatalf("вариант без AUDIO-группы:\n%s", text)
	}
	for _, sub := range []string{"0", "1", "2"} {
		playlist := filepath.Join(outDir, sub, "index.m3u8")
		if _, err := os.Stat(playlist); err != nil {
			t.Fatalf("нет плейлиста варианта %s: %v", sub, err)
		}
	}
	if st, err := os.Stat(filepath.Join(outDir, "1", "seg_00000.ts")); err != nil || st.Size() == 0 {
		t.Fatalf("нет сегмента озвучки: %v", err)
	}
}
