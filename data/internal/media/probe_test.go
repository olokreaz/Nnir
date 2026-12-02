package media

import (
	"strings"
	"testing"
)

// Главы должны стать валидным WebVTT: заголовок, таймкоды с часами и
// подписанная реплика. Именно это читает VidStack как <track kind="chapters">.
func TestChaptersVTT(t *testing.T) {
	vtt := ChaptersVTT([]Chapter{
		{Title: "Intro", Start: 0, End: 8, Dur: 8},
		{Title: "Part A --> the beginning", Start: 8, End: 20, Dur: 12},
	})
	if !strings.HasPrefix(vtt, "WEBVTT\n\n") {
		t.Fatalf("нет заголовка WEBVTT: %q", vtt)
	}
	for _, want := range []string{
		"00:00:00.000 --> 00:00:08.000\nIntro",
		"00:00:08.000 --> 00:00:20.000\nPart A → the beginning",
	} {
		if !strings.Contains(vtt, want) {
			t.Fatalf("нет реплики %q в:\n%s", want, vtt)
		}
	}
	if strings.Contains(vtt, "--> the beginning") {
		t.Fatalf("в тексте остался разделитель таймкода: %q", vtt)
	}
}

// Пустой список глав — пустой, но валидный файл (заголовок + пустая строка).
func TestChaptersVTTEmpty(t *testing.T) {
	if got := ChaptersVTT(nil); got != "WEBVTT\n\n" {
		t.Fatalf("пустой VTT: %q", got)
	}
}

// Нулевая длина главы не должна давать реплику нулевой длины: иначе на
// таймлайне появляется деление, которое невозможно нажать.
func TestChaptersVTTZeroLength(t *testing.T) {
	vtt := ChaptersVTT([]Chapter{{Title: "ED", Start: 18, End: 18}})
	if !strings.Contains(vtt, "00:00:18.000 --> 00:00:18.500") {
		t.Fatalf("нулевая глава не растянута: %q", vtt)
	}
}

// VTTTime форматирует часы/минуты/секунды с миллисекундами.
func TestVTTTime(t *testing.T) {
	cases := map[float64]string{0: "00:00:00.000", 65.5: "00:01:05.500", 3723.25: "01:02:03.250"}
	for in, want := range cases {
		if got := VTTTime(in); got != want {
			t.Fatalf("VTTTime(%v) = %q, ждали %q", in, got, want)
		}
	}
}

// Видео-кодеки: HEVC и AC-3 считаются несовместимыми (нужен HLS/копия).
func TestBrowserPlayable(t *testing.T) {
	ok := &Info{Video: "h264", Audio: "aac", Format: "mov,mp4,m4a,3gp,3g2,mj2"}
	if !ok.BrowserPlayable() {
		t.Fatal("h264+aac в mp4 должен играть напрямую")
	}
	bad := &Info{Video: "hevc", Audio: "ac3", Format: "matroska,webm"}
	if bad.BrowserPlayable() {
		t.Fatal("hevc+ac3 не должен считаться совместимым")
	}
	// Файл без звуковой дорожки — частый случай у тестовых клипов и скринкастов:
	// чинить нечего, аудио-копия не нужна.
	silent := &Info{Video: "h264", Audio: "", Format: "mov,mp4"}
	if !silent.BrowserPlayable() {
		t.Fatal("h264 без звука должен играть напрямую")
	}
	// HEVC без звука — всё равно HLS.
	if (&Info{Video: "hevc", Audio: "", Format: "mov,mp4"}).BrowserPlayable() {
		t.Fatal("hevc без звука должен требовать HLS")
	}
}
