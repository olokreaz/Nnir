// Package media — ffprobe/ffmpeg: кодеки, главы, превью, веб-копии и HLS.
package media

import (
	"context"
	"encoding/json"
	"fmt"
	"os/exec"
	"strconv"
	"strings"
	"time"
)

// AudioOK/VideoOK — кодеки, которые браузеры декодируют без транскода.
var (
	audioOK = map[string]bool{"aac": true, "mp3": true, "opus": true, "vorbis": true}
	videoOK = map[string]bool{"h264": true, "vp8": true, "vp9": true, "av1": true}
)

type Info struct {
	Duration float64
	Video    string
	Audio    string
	Channels int
	Format   string
	// AudioTracks — все аудиодорожки файла: у многоголосых раздач их несколько.
	AudioTracks []AudioTrack
}

// AudioTrack — одна аудиодорожка. Index — порядок среди звуковых потоков
// (его и ждёт ffmpeg в -map 0:a:N и -var_stream_map a:N).
type AudioTrack struct {
	Index    int    `json:"index"`
	Stream   int    `json:"stream"`
	Codec    string `json:"codec"`
	Channels int    `json:"channels"`
	Language string `json:"language"`
	Title    string `json:"title"`
	Default  bool   `json:"default"`
}

// Probe читает кодеки, дорожки и длительность файла.
func Probe(ctx context.Context, ffprobe, path string) (*Info, error) {
	ctx, cancel := context.WithTimeout(ctx, 40*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, ffprobe, "-v", "error", "-print_format", "json",
		"-show_streams", "-show_format", path).Output()
	if err != nil {
		return nil, fmt.Errorf("ffprobe %s: %w", path, err)
	}
	var raw struct {
		Streams []struct {
			Index       int               `json:"index"`
			CodecType   string            `json:"codec_type"`
			CodecName   string            `json:"codec_name"`
			Channels    int               `json:"channels"`
			Tags        map[string]string `json:"tags"`
			Disposition struct {
				Default int `json:"default"`
			} `json:"disposition"`
		} `json:"streams"`
		Format struct {
			Duration   string `json:"duration"`
			FormatName string `json:"format_name"`
		} `json:"format"`
	}
	if err := json.Unmarshal(out, &raw); err != nil {
		return nil, err
	}
	info := &Info{Format: raw.Format.FormatName}
	info.Duration, _ = strconv.ParseFloat(raw.Format.Duration, 64)
	for _, s := range raw.Streams {
		switch s.CodecType {
		case "video":
			if info.Video == "" {
				info.Video = s.CodecName
			}
		case "audio":
			if info.Audio == "" {
				info.Audio = s.CodecName
				info.Channels = s.Channels
			}
			info.AudioTracks = append(info.AudioTracks, AudioTrack{
				Index:    len(info.AudioTracks),
				Stream:   s.Index,
				Codec:    s.CodecName,
				Channels: s.Channels,
				Language: strings.ToLower(strings.TrimSpace(s.Tags["language"])),
				Title:    strings.TrimSpace(s.Tags["title"]),
				Default:  s.Disposition.Default == 1,
			})
		}
	}
	return info, nil
}

// BrowserPlayable — файл пойдёт в <video> как есть (mp4/webm + знакомые кодеки).
func (i *Info) BrowserPlayable() bool {
	if i == nil {
		return false
	}
	// Файл без звуковой дорожки тоже нормален: чинить нечего.
	if !videoOK[i.Video] || (i.Audio != "" && !audioOK[i.Audio]) {
		return false
	}
	return strings.Contains(i.Format, "mp4") || strings.Contains(i.Format, "webm") ||
		strings.Contains(i.Format, "matroska")
}

// Chapter — глава видеофайла.
type Chapter struct {
	Title string  `json:"title"`
	Start float64 `json:"start"`
	End   float64 `json:"end"`
	Dur   float64 `json:"dur"`
}

// Chapters читает главы контейнера и нормализует концы: у последней метки
// end_time часто нулевой, а на таймлайне это дырка.
func Chapters(ctx context.Context, ffprobe, path string) ([]Chapter, error) {
	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, ffprobe, "-v", "quiet", "-show_chapters",
		"-show_format", "-print_format", "json", path).Output()
	if err != nil {
		return []Chapter{}, nil // нет глав — не ошибка
	}
	var raw struct {
		Chapters []struct {
			StartTime string            `json:"start_time"`
			EndTime   string            `json:"end_time"`
			Tags      map[string]string `json:"tags"`
		} `json:"chapters"`
		Format struct {
			Duration string `json:"duration"`
		} `json:"format"`
	}
	if err := json.Unmarshal(out, &raw); err != nil {
		return []Chapter{}, nil
	}
	duration, _ := strconv.ParseFloat(raw.Format.Duration, 64)
	chapters := make([]Chapter, 0, len(raw.Chapters))
	for i, ch := range raw.Chapters {
		start, _ := strconv.ParseFloat(ch.StartTime, 64)
		end, _ := strconv.ParseFloat(ch.EndTime, 64)
		title := strings.TrimSpace(ch.Tags["title"])
		if title == "" {
			continue
		}
		if end <= start {
			if i+1 < len(raw.Chapters) {
				end, _ = strconv.ParseFloat(raw.Chapters[i+1].StartTime, 64)
			}
			if end <= start {
				if duration > start {
					end = duration
				} else {
					end = start + 1
				}
			}
		}
		chapters = append(chapters, Chapter{
			Title: title,
			Start: round3(start),
			End:   round3(end),
			Dur:   round3(max(0, end-start)),
		})
	}
	return chapters, nil
}

func round3(v float64) float64 {
	return float64(int64(v*1000+0.5)) / 1000
}

// ChaptersVTT — главы как WebVTT для <track kind="chapters">.
func ChaptersVTT(chapters []Chapter) string {
	var b strings.Builder
	b.WriteString("WEBVTT\n\n")
	for i, ch := range chapters {
		start := max(0, ch.Start)
		end := max(start+0.5, ch.End)
		fmt.Fprintf(&b, "%d\n%s --> %s\n%s\n\n", i+1, VTTTime(start), VTTTime(end), vttText(ch.Title))
	}
	return b.String()
}

// VTTTime форматирует секунды как «HH:MM:SS.mmm».
func VTTTime(sec float64) string {
	if sec < 0 {
		sec = 0
	}
	h := int(sec) / 3600
	m := (int(sec) % 3600) / 60
	s := sec - float64(h*3600+m*60)
	return fmt.Sprintf("%02d:%02d:%06.3f", h, m, s)
}

func vttText(title string) string {
	text := strings.Join(strings.Fields(title), " ")
	text = strings.ReplaceAll(text, "-->", "→")
	if text == "" {
		return "Глава"
	}
	return text
}
