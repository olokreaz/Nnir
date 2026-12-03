package api

import (
	"strings"
	"testing"
)

// hls.js запрашивает сегменты отдельными GET-ами без наших заголовков, поэтому
// токен из query плейлиста обязан переехать в ссылки сегментов.
func TestRewritePlaylistAddsToken(t *testing.T) {
	in := "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg_00000.ts\n#EXTINF:2.0,\nseg_00001.ts\n#EXT-X-ENDLIST\n"
	out := string(rewritePlaylist([]byte(in), "abc123"))
	want := "#EXTINF:6.0,\nseg_00000.ts?token=abc123\n"
	if !strings.Contains(out, want) {
		t.Fatalf("сегмент без токена:\n%s", out)
	}
	if !strings.Contains(out, "seg_00001.ts?token=abc123") {
		t.Fatalf("второй сегмент без токена:\n%s", out)
	}
	if strings.Contains(out, "#EXTM3U?token") || strings.Contains(out, "#EXT-X-ENDLIST?token") {
		t.Fatalf("теги испорчены:\n%s", out)
	}
}

// Токен со спецсимволами должен экранироваться, а EXT-X-KEY — получать токен
// в URI, иначе ключ шифрования не скачается.
func TestRewritePlaylistKeyURI(t *testing.T) {
	in := "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"\nseg.ts\n"
	out := string(rewritePlaylist([]byte(in), "a b"))
	if !strings.Contains(out, `URI="key.bin?token=a+b"`) {
		t.Fatalf("ключ без токена: %s", out)
	}
	if !strings.Contains(out, "seg.ts?token=a+b") {
		t.Fatalf("сегмент без токена: %s", out)
	}
}

// Мастер-плейлист с озвучками: токен нужен и в URI аудиогрупп (EXT-X-MEDIA),
// и в ссылках на варианты, иначе hls.js получит 401 на вторую дорожку.
func TestRewritePlaylistMasterAudio(t *testing.T) {
	in := "#EXTM3U\n" +
		"#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"aud\",NAME=\"Русский\",LANGUAGE=\"ru\",DEFAULT=YES,URI=\"1/index.m3u8\"\n" +
		"#EXT-X-STREAM-INF:BANDWIDTH=2000000,AUDIO=\"aud\"\n" +
		"0/index.m3u8\n"
	out := string(rewritePlaylist([]byte(in), "abc"))
	if !strings.Contains(out, `URI="1/index.m3u8?token=abc"`) {
		t.Fatalf("аудиогруппа без токена:\n%s", out)
	}
	if !strings.Contains(out, "0/index.m3u8?token=abc") {
		t.Fatalf("вариант без токена:\n%s", out)
	}
	if strings.Contains(out, "#EXT-X-MEDIA?token") {
		t.Fatalf("тег испорчен:\n%s", out)
	}
}

// Пути HLS: только известные имена и одна папка варианта, без выхода наружу.
func TestHLSRelPath(t *testing.T) {
	good := []string{"index.m3u8", "master.m3u8", "seg_00001.ts", "init.mp4", "0/index.m3u8", "12/seg_00042.ts"}
	for _, p := range good {
		if _, ok := hlsRelPath(p); !ok {
			t.Fatalf("отклонили легальный путь %q", p)
		}
	}
	bad := []string{"", "../secret", "0/../1/index.m3u8", "index.m3u8/../../x", "aud/index.m3u8",
		"0/evil.sh", "seg_1.ts/../x", `0\index.m3u8`, "master.m3u8.bak"}
	for _, p := range bad {
		if _, ok := hlsRelPath(p); ok {
			t.Fatalf("пропустили нелегальный путь %q", p)
		}
	}
}
