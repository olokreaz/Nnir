package media

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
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

// HLS 打包: сегменты TS + VOD-плейлист. Нужен, когда браузер не берёт файл
// напрямую (HEVC, AC-3 и т.п.) — тогда отдаём адаптивный поток через hls.js.
func EnsureHLS(ctx context.Context, p Paths, source, outDir string) (string, error) {
	index := filepath.Join(outDir, "index.m3u8")
	if info, err := os.Stat(index); err == nil && info.Size() > 0 {
		return index, nil
	}
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", err
	}
	ctx, cancel := context.WithTimeout(ctx, 6*time.Hour)
	defer cancel()
	args := []string{"-y", "-v", "error", "-i", source, "-map", "0:v:0", "-map", "0:a:0?",
		"-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
		"-c:a", "aac", "-ac", "2", "-b:a", "160k",
		"-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
		"-hls_segment_filename", filepath.Join(outDir, "seg_%05d.ts"), index}
	if err := exec.CommandContext(ctx, p.FFmpeg, args...).Run(); err != nil {
		return "", fmt.Errorf("ffmpeg hls: %w", err)
	}
	return index, nil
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

// NeedHLS — файл нельзя отдать прогрессивно (видео-кодек не браузерный).
func NeedHLS(ctx context.Context, p Paths, source string) bool {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return true // не смогли прочитать — пусть соберётся, хуже не будет
	}
	return !videoOK[info.Video]
}

// NeedWebCopy — звук не браузерный (AC-3/DTS), нужна AAC-копия.
func NeedWebCopy(ctx context.Context, p Paths, source string) bool {
	info, err := Probe(ctx, p.FFprobe, source)
	if err != nil {
		return true
	}
	return info.Audio != "" && !audioOK[info.Audio]
}
