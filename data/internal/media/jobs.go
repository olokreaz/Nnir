package media

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Paths — то, что нужно заданиям: бинари и корень скачанных файлов.
type Paths struct {
	FFmpeg  string
	FFprobe string
	Streams string
}

// previewStamp — момент кадра для превью: 18% длительности, но не у самого края.
func previewStamp(duration float64) float64 {
	stamp := duration * 0.18
	if stamp < 1 {
		stamp = 1
	}
	if duration-1 > 0 && stamp > duration-1 {
		stamp = duration - 1
	}
	return stamp
}

// EnsurePreview делает кадр-миниатюру серии: <dir>/<name>.nnir-preview.jpg.
// Свежий кадр переиспользуется (сравнение по mtime с исходником).
func EnsurePreview(ctx context.Context, p Paths, source string) (string, error) {
	out := strings.TrimSuffix(source, filepath.Ext(source)) + ".nnir-preview.jpg"
	srcInfo, err := os.Stat(source)
	if err != nil {
		return "", err
	}
	if outInfo, err := os.Stat(out); err == nil && outInfo.ModTime().After(srcInfo.ModTime()) && outInfo.Size() > 0 {
		return out, nil
	}
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return "", err
	}
	if info.Duration <= 2 {
		return "", fmt.Errorf("файл слишком короткий для превью")
	}
	ctx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, p.FFmpeg, "-y", "-v", "error",
		"-ss", fmt.Sprintf("%.2f", previewStamp(info.Duration)), "-i", source,
		"-frames:v", "1", "-vf", "scale=480:-2", out)
	if err := cmd.Run(); err != nil {
		return "", fmt.Errorf("ffmpeg превью: %w", err)
	}
	return out, nil
}

// EnsureOrderPreview обновляет общий постер заказа (<dir>/preview.jpg) по
// первому файлу — его показывает карточка в «Недавних».
func EnsureOrderPreview(ctx context.Context, p Paths, first string) (string, error) {
	dir := filepath.Dir(first)
	out := filepath.Join(dir, "preview.jpg")
	if outInfo, err := os.Stat(out); err == nil && outInfo.Size() > 0 {
		return out, nil
	}
	info, err := Probe(ctx, p.FFprobe, first)
	if err != nil || info.Duration <= 2 {
		return "", fmt.Errorf("нет данных для превью")
	}
	ctx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, p.FFmpeg, "-y", "-v", "error",
		"-ss", fmt.Sprintf("%.2f", previewStamp(info.Duration)), "-i", first,
		"-frames:v", "1", "-vf", "scale=640:-2", out)
	if err := cmd.Run(); err != nil {
		return "", fmt.Errorf("ffmpeg превью заказа: %w", err)
	}
	return out, nil
}

// WebCopyPath — путь браузерной копии для файла.
func WebCopyPath(source string) string {
	return strings.TrimSuffix(source, filepath.Ext(source)) + ".web.mp4"
}

// EnsureWebCopy собирает <name>.web.mp4: видео копируется, звук — в AAC 2.0.
// Возвращает путь копии; если файл и так играет, копия не нужна ("" , nil).
func EnsureWebCopy(ctx context.Context, p Paths, source string) (string, error) {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return "", err
	}
	if info.Audio == "" || audioOK[info.Audio] {
		return "", nil // звука нет или он совместим — отдаём оригинал
	}
	if !videoOK[info.Video] {
		// Видео (HEVC и пр.) браузер не декодирует вообще — копия не поможет,
		// такой файл играется через HLS (см. EnsureHLS).
		return "", nil
	}
	out := WebCopyPath(source)
	srcInfo, err := os.Stat(source)
	if err != nil {
		return "", err
	}
	if outInfo, err := os.Stat(out); err == nil && outInfo.Size() > 1<<20 && outInfo.ModTime().After(srcInfo.ModTime()) {
		return out, nil
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Hour)
	defer cancel()
	args := []string{"-y", "-v", "error", "-i", source, "-map", "0:v:0", "-map", "0:a:0?",
		"-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k",
		"-movflags", "+faststart", out}
	if err := exec.CommandContext(ctx, p.FFmpeg, args...).Run(); err != nil {
		os.Remove(out) //nolint:errcheck // битую копию не оставляем
		return "", fmt.Errorf("ffmpeg веб-копия: %w", err)
	}
	return out, nil
}

// EnsureHLS собирает HLS. Если в файле несколько озвучек, делает мастер-плейлист
// с отдельными аудиогруппами: тогда плеер показывает выбор дорожки. Видео при
// этом копируется (если кодек браузерный) — перекодировать весь фильм не нужно.
// Возвращает путь к плейлисту и список дорожек (для mediaInfo заказа).
func EnsureHLS(ctx context.Context, p Paths, source, outDir string) (string, []AudioTrack, error) {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return "", nil, err
	}
	tracks := info.AudioTracks
	multi := len(tracks) > 1
	target := filepath.Join(outDir, "index.m3u8")
	if multi {
		target = filepath.Join(outDir, "master.m3u8")
	}
	if st, err := os.Stat(target); err == nil && st.Size() > 0 {
		return target, tracks, nil
	}
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 6*time.Hour)
	defer cancel()
	if multi {
		// Видео и каждая озвучка собираются отдельными HLS-потоками, а мастер
		// пишем сами: ffmpeg подставляет name в путь и не даёт человеческих
		// подписей в EXT-X-MEDIA, да и лишние audio-only варианты в списке
		// качеств плееру не нужны.
		if err := os.MkdirAll(filepath.Join(outDir, "0"), 0o755); err != nil {
			return "", nil, err
		}
		videoArgs := []string{"-y", "-v", "error", "-i", source, "-map", "0:v:0"}
		if videoOK[info.Video] {
			videoArgs = append(videoArgs, "-c:v", "copy")
		} else {
			videoArgs = append(videoArgs, "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p")
		}
		videoArgs = append(videoArgs, "-an", "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
			"-hls_segment_filename", filepath.Join(outDir, "0", "seg_%05d.ts"),
			filepath.Join(outDir, "0", "index.m3u8"))
		if out, err := exec.CommandContext(ctx, p.FFmpeg, videoArgs...).CombinedOutput(); err != nil {
			return "", nil, fmt.Errorf("ffmpeg hls видео: %w: %s", err, strings.TrimSpace(string(out)))
		}
		for i := range tracks {
			dir := filepath.Join(outDir, strconv.Itoa(i+1))
			if err := os.MkdirAll(dir, 0o755); err != nil {
				return "", nil, err
			}
			audioArgs := []string{"-y", "-v", "error", "-i", source,
				"-map", fmt.Sprintf("0:a:%d", i), "-vn",
				"-c:a", "aac", "-ac", "2", "-b:a", "160k",
				"-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
				"-hls_segment_filename", filepath.Join(dir, "seg_%05d.ts"),
				filepath.Join(dir, "index.m3u8")}
			if out, err := exec.CommandContext(ctx, p.FFmpeg, audioArgs...).CombinedOutput(); err != nil {
				return "", nil, fmt.Errorf("ffmpeg hls дорожка %d: %w: %s", i, err, strings.TrimSpace(string(out)))
			}
		}
		bandwidth := 0
		if st, err := os.Stat(source); err == nil && info.Duration > 0 {
			bandwidth = int(float64(st.Size()*8) / info.Duration)
		}
		if err := os.WriteFile(target, hlsMaster(tracks, bandwidth), 0o644); err != nil {
			return "", nil, err
		}
		return target, tracks, nil
	}
	args := []string{"-y", "-v", "error", "-i", source, "-map", "0:v:0", "-map", "0:a:0?"}
	if videoOK[info.Video] {
		args = append(args, "-c:v", "copy")
	} else {
		args = append(args, "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p")
	}
	args = append(args, "-c:a", "aac", "-ac", "2", "-b:a", "160k",
		"-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
		"-hls_segment_filename", filepath.Join(outDir, "seg_%05d.ts"),
		target)
	if out, err := exec.CommandContext(ctx, p.FFmpeg, args...).CombinedOutput(); err != nil {
		return "", nil, fmt.Errorf("ffmpeg hls: %w: %s", err, strings.TrimSpace(string(out)))
	}
	return target, tracks, nil
}

// hlsMaster собирает мастер-плейлист: один видео-вариант и аудиогруппа с
// подписями дорожек. DEFAULT=YES ровно у одной — той, что помечена в файле
// (иначе плеер возьмёт первую).
func hlsMaster(tracks []AudioTrack, bandwidth int) []byte {
	if bandwidth <= 0 {
		bandwidth = 2_000_000
	}
	var b strings.Builder
	b.WriteString("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n")
	defaultIdx := 0
	for i, t := range tracks {
		if t.Default {
			defaultIdx = i
			break
		}
	}
	for i, t := range tracks {
		def := "NO"
		if i == defaultIdx {
			def = "YES"
		}
		fmt.Fprintf(&b,
			"#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"aud\",NAME=\"%s\",LANGUAGE=\"%s\",DEFAULT=%s,AUTOSELECT=YES,URI=\"%d/index.m3u8\"\n",
			hlsName(t, i), hlsLanguage(t.Language), def, i+1)
	}
	fmt.Fprintf(&b, "#EXT-X-STREAM-INF:BANDWIDTH=%d,AUDIO=\"aud\"\n0/index.m3u8\n", bandwidth)
	return []byte(b.String())
}

// hlsLanguage — язык для EXT-X-MEDIA: только буквы и дефис, иначе "und"
// (ffmpeg не должен получить запятую/кавычку из тегов файла).
func hlsLanguage(lang string) string {
	lang = strings.ToLower(strings.TrimSpace(lang))
	if lang == "" {
		return "und"
	}
	for _, r := range lang {
		if !(r >= 'a' && r <= 'z') && r != '-' {
			return "und"
		}
	}
	if len(lang) < 2 || len(lang) > 12 {
		return "und"
	}
	return lang
}

// hlsName — подпись дорожки в меню плеера. Пробелы, запятые и двоеточия
// ломают синтаксис -var_stream_map (там они разделители), поэтому они
// заменяются подчёркиваниями; фронт показывает их как пробелы.
func hlsName(t AudioTrack, i int) string {
	name := strings.TrimSpace(t.Title)
	if name == "" {
		switch t.Language {
		case "ru", "rus":
			name = "Русский"
		case "ja", "jpn":
			name = "Японский"
		case "en", "eng":
			name = "Английский"
		default:
			name = fmt.Sprintf("Дорожка_%d", i+1)
		}
	}
	name = strings.NewReplacer(",", "_", ":", "_", "\"", "_", " ", "_").Replace(name)
	name = strings.Join(strings.Fields(name), "_")
	name = strings.Trim(name, "_")
	if name == "" {
		name = fmt.Sprintf("Дорожка_%d", i+1)
	}
	return name
}

// Playable — короткий ответ, нужен ли HLS для файла.
func Playable(ctx context.Context, p Paths, source string) (bool, error) {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return false, err
	}
	return info.BrowserPlayable(), nil
}

// RemuxMp4 перекладывает mkv в mp4 без перекодирования (Chromium не открывает
// Matroska в <video>). Возвращает путь нового файла.
func RemuxMp4(ctx context.Context, p Paths, source string) (string, error) {
	out := strings.TrimSuffix(source, filepath.Ext(source)) + ".mp4"
	if info, err := os.Stat(out); err == nil && info.Size() > 1<<20 {
		return out, nil
	}
	tmp := out + ".tmp"
	ctx, cancel := context.WithTimeout(ctx, 2*time.Hour)
	defer cancel()
	if err := exec.CommandContext(ctx, p.FFmpeg, "-y", "-v", "error", "-i", source,
		"-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp).Run(); err != nil {
		os.Remove(tmp) //nolint:errcheck
		return "", fmt.Errorf("ffmpeg remux: %w", err)
	}
	if err := os.Rename(tmp, out); err != nil {
		os.Remove(tmp) //nolint:errcheck
		return "", err
	}
	return out, nil
}

// NeedHLS — файл нельзя отдать прогрессивно (видео-кодек не браузерный) или в
// нём несколько озвучек: тогда только HLS умеет переключать дорожки в плеере.
func NeedHLS(ctx context.Context, p Paths, source string) bool {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return true // не смогли прочитать — пусть соберётся, хуже не будет
	}
	return !videoOK[info.Video] || len(info.AudioTracks) > 1
}

// NeedWebCopy — звук не браузерный (AC-3/DTS), нужна AAC-копия.
func NeedWebCopy(ctx context.Context, p Paths, source string) bool {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return true
	}
	return info.Audio != "" && !audioOK[info.Audio]
}
