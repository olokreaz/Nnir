package torrent

import (
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// EpisodeFile — видеофайл раздачи с номером серии.
type EpisodeFile struct {
	Path    string `json:"-"`
	Name    string `json:"name"`
	Size    int64  `json:"size"`
	Rel     string `json:"rel"`
	Season  int    `json:"season"`
	Episode int    `json:"episode"`
	Label   string `json:"label"`
}

var (
	// S01E05 / s1.e5 / S01 E05
	reSxxExx = regexp.MustCompile(`(?i)s(\d{1,2})\s*[ex]\s*\.?\s*(\d{1,4})`)
	// 1x05
	reNxM = regexp.MustCompile(`(?i)(\d{1,2})\s*x\s*\.?\s*(\d{1,4})`)
	// episode 5 / серия 5 / эпизод 5 / ep.5
	reWordEp = regexp.MustCompile(`(?i)(?:ep(?:isode)?|серия|эпизод|ep)\.?\s*[^0-9]{0,2}(\d{1,4})`)
	// «(05)», «[05]», « - 05», «_05», «05 » — число в имени
	reBareNum = regexp.MustCompile(`\d{1,4}(?:\.5)?`)
	// Сезон: «Season 1» / «Сезон 1» / хвост «...s1».
	reSeason = regexp.MustCompile(`(?i)(?:season|сезон)\s*[-—]?\s*(\d{1,2})|s(\d{1,2})$`)
)

var videoExts = map[string]bool{
	".mp4": true, ".mkv": true, ".avi": true, ".mov": true,
	".webm": true, ".m4v": true, ".mpg": true, ".ts": true, ".flv": true,
}

// IsVideo — файл похож на видео по расширению.
func IsVideo(path string) bool {
	return videoExts[strings.ToLower(filepath.Ext(path))]
}

// DetectEpisodes сопоставляет видеофайлам сезон/серию и сортирует по (season, episode).
// Правила по приоритету: SxxExx → NxMM → «серия/ep N» → число в имени
// (годы 19xx/20xx и числа >200 отбрасываются). Точность достаточна для
// типовых раздач rutor/TPB/nyaa.
func DetectEpisodes(files []string, streamsDir string) []EpisodeFile {
	out := make([]EpisodeFile, 0, len(files))
	for _, full := range files {
		name := filepath.Base(full)
		// Файла может уже не быть: mkv переложили в mp4 и удалили оригинал.
		// В заказ попадают только то, что реально лежит на диске, — иначе
		// плеер получит путь в никуда.
		info, err := os.Stat(full)
		if err != nil {
			continue
		}
		size := info.Size()
		stem := strings.TrimSuffix(name, filepath.Ext(name))

		season := 0
		// Сезон из папки («Season 1» / «Сезон 1»), затем из имени.
		for _, part := range strings.Split(filepath.Dir(full), string(filepath.Separator)) {
			if m := reSeason.FindStringSubmatch(part); m != nil {
				if n := firstNum(m[1], m[2]); n > 0 {
					season = n
					break
				}
			}
		}

		episode := 0
		if m := reSxxExx.FindStringSubmatch(stem); m != nil {
			episode = toIntString(m[2])
			if season == 0 {
				season = toIntString(m[1])
			}
		} else if m := reNxM.FindStringSubmatch(stem); m != nil {
			episode = toIntString(m[2])
			if season == 0 {
				season = toIntString(m[1])
			}
		} else if m := reWordEp.FindStringSubmatch(stem); m != nil {
			episode = toIntString(m[1])
		} else {
			episode = bareEpisode(stem)
			if episode == 0 {
				// Только имя файла, а не полный путь: в пути есть каталоги
				// вроде «Season 1/2» или временные «001», и их цифры раньше
				// принимались за номер серии.
				episode = bareEpisode(strings.ToLower(stem))
			}
		}

		rel, err := filepath.Rel(streamsDir, full)
		if err != nil {
			rel = filepath.Base(full)
		}
		if season == 0 {
			season = 1
		}
		label := name
		switch {
		case episode > 0 && season > 0:
			label = sprintfSxxExx(season, episode)
		case episode > 0:
			label = "E" + pad2(episode)
		}
		out = append(out, EpisodeFile{
			Path: full, Name: name, Size: size, Rel: filepath.ToSlash(rel),
			Season: season, Episode: episode, Label: label,
		})
	}
	sort.SliceStable(out, func(i, j int) bool {
		if out[i].Season != out[j].Season {
			return out[i].Season < out[j].Season
		}
		if out[i].Episode != out[j].Episode {
			return out[i].Episode < out[j].Episode
		}
		return out[i].Name < out[j].Name
	})
	return out
}

// bareEpisode ищет «голое» число серии в имени, отбрасывая годы, 1080/720 и т.п.
func bareEpisode(stem string) int {
	for _, loc := range reBareNum.FindAllStringIndex(stem, -1) {
		tok := stem[loc[0]:loc[1]]
		n := toIntString(tok)
		if n <= 0 || n > 200 || (n >= 1900 && n <= 2100) {
			continue
		}
		// Не берём число, приклеенное к букве/цифре (1x05, 1080p, S01).
		if loc[0] > 0 {
			prev := stem[loc[0]-1]
			if prev >= '0' && prev <= '9' || prev == 's' || prev == 'S' || prev == 'x' || prev == 'X' {
				continue
			}
		}
		if loc[1] < len(stem) {
			next := stem[loc[1]]
			if next >= '0' && next <= '9' || next == 'p' || next == 'P' || next == 'e' || next == 'E' || next == 'x' || next == 'X' || next == 'i' || next == 'I' {
				continue
			}
		}
		return n
	}
	return 0
}

func firstNum(a, b string) int {
	if a != "" {
		return toIntString(a)
	}
	return toIntString(b)
}

func toIntString(s string) int {
	n, err := strconv.Atoi(strings.TrimSpace(s))
	if err != nil {
		return 0
	}
	return n
}

func pad2(n int) string {
	if n < 10 {
		return "0" + strconv.Itoa(n)
	}
	return strconv.Itoa(n)
}

func sprintfSxxExx(season, episode int) string {
	s := "S" + pad2(season)
	if season > 99 {
		s = "S" + strconv.Itoa(season)
	}
	return s + "E" + pad2(episode)
}

// PickMediaFile — самый крупный видеофайл (для одиночного фильма).
func PickMediaFile(files []string) string {
	best, bestSize := "", int64(-1)
	for _, f := range files {
		if !IsVideo(f) {
			continue
		}
		info, err := os.Stat(f)
		if err != nil {
			continue
		}
		if info.Size() > bestSize {
			best, bestSize = f, info.Size()
		}
	}
	return best
}
