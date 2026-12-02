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
