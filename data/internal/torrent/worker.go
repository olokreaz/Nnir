package torrent

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"time"

	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/media"
)

// Worker — очередь скачиваний: берёт queued-заказ, гоняет aria2, по готовности
// раскладывает серии, делает превью и ставит медиа-задачи (веб-копия, HLS).
// TaskStore — минимум, который воркеру нужен от хранилища. Реализуется и общей
// базой (db.Store), и очередью в nnir_media (db.Tasks).
type TaskStore interface {
	RequeueStale(ctx context.Context) (int, error)
	ClaimQueuedOrder(ctx context.Context) (*db.Order, error)
	UpdateOrder(ctx context.Context, id string, in *db.OrderInput) error
	EnqueueJob(ctx context.Context, kind, orderID, file string, episode int) error
}

type Worker struct {
	Store TaskStore
	RPC   *RPC
	Paths media.Paths
	Log   *slog.Logger
	HLS   bool

	Poll      time.Duration // как часто смотреть очередь
	PollAria  time.Duration // как часто опрашивать прогресс
	StallTime time.Duration // сколько ждать роста прогресса до отмены
}

// Run запускает цикл; выход — по отмене контекста.
func (w *Worker) Run(ctx context.Context) {
	if w.Poll == 0 {
		w.Poll = 2 * time.Second
	}
	if w.PollAria == 0 {
		w.PollAria = 2 * time.Second
	}
	if w.StallTime == 0 {
		w.StallTime = 10 * time.Minute
	}

	// Демон aria2 стартует вместе с сервисом и не помнит старые gid —
	// всё, что висело в downloading, возвращаем в очередь.
	if n, err := w.Store.RequeueStale(ctx); err == nil && n > 0 {
		w.Log.Info("в очередь возвращены застрявшие загрузки", "count", n)
	}

	for {
		select {
		case <-ctx.Done():
			return
		case <-time.After(w.Poll):
		}
		for {
			order, err := w.Store.ClaimQueuedOrder(ctx)
			if errors.Is(err, db.ErrNotFound) {
				break
			}
			if err != nil {
				w.Log.Error("claim order", "err", err)
				break
			}
			w.process(ctx, order)
		}
	}
}

func (w *Worker) set(orderID, status string, in *db.OrderInput) {
	in.Status = status
	if err := w.Store.UpdateOrder(context.Background(), orderID, in); err != nil {
		w.Log.Error("update order", "order", orderID, "err", err)
	}
}

func (w *Worker) fail(orderID, msg string) {
	w.Log.Warn("заказ не скачался", "order", orderID, "err", msg)
	zero := 0.0
	w.set(orderID, "error", &db.OrderInput{Progress: &zero, Error: &msg})
}

func (w *Worker) process(ctx context.Context, o *db.Order) {
	const downloading = "downloading"
	w.Log.Info("качаю заказ", "order", o.ID, "title", o.Title, "episode", o.Episode)
	if o.Magnet == "" {
		w.fail(o.ID, "нет magnet-ссылки")
		return
	}

	work := filepath.Join(w.Paths.Streams, o.ID)
	if err := os.MkdirAll(work, 0o755); err != nil {
		w.fail(o.ID, "не удалось создать папку заказа: "+err.Error())
		return
	}

	gid, err := w.RPC.AddMagnet(ctx, o.Magnet, work)
	if err != nil {
		w.fail(o.ID, "aria2 недоступен: "+err.Error())
		return
	}
	defer w.RPC.Remove(ctx, gid)

	lastProgress := -1.0
	var stalledSince time.Time
	final := ""

	for {
		select {
		case <-ctx.Done():
			return
		case <-time.After(w.PollAria):
		}

		st, err := w.RPC.TellStatus(ctx, gid)
		if err != nil {
			// демон моргнул — попробуем ещё раз на следующем тике
			continue
		}

		if st.Status == "complete" || st.Status == "removed" {
			// aria2 завершает МЕТАДАННЫ magnet отдельным «complete», пока данные
			// качаются другим gid. Финал — только когда нет хвостов .aria2.
			if !hasControlFiles(work) {
				final = st.Status
				break
			}
			if next := w.activeGIDFor(ctx, work); next != "" && next != gid {
				w.Log.Info("метаданные готовы, переключаюсь на загрузку данных", "order", o.ID, "gid", next)
				gid = next
				continue
			}
		}
		if st.Status == "error" && !hasControlFiles(work) {
			final = "error"
			break
		}

		total, _ := strconv.ParseInt(st.TotalLength, 10, 64)
		done, _ := strconv.ParseInt(st.CompletedLength, 10, 64)
		progress := 0.0
		if total > 0 {
			progress = float64(done) / float64(total)
		}
		if progress != lastProgress {
			lastProgress = progress
			stalledSince = time.Time{}
			w.set(o.ID, downloading, &db.OrderInput{Progress: &progress})
		} else {
			if stalledSince.IsZero() {
				stalledSince = time.Now()
			}
			if time.Since(stalledSince) > w.StallTime {
				w.fail(o.ID, "Раздача без сидов или недоступна — данных нет. Выберите другую раздачу или подождите и повторите.")
				return
			}
		}
	}

	if final != "complete" {
		w.fail(o.ID, "aria2: загрузка не завершена")
		return
	}

	w.finalize(ctx, o, work)
}

// activeGIDFor ищет активную загрузку, которая идёт в папку заказа.
func (w *Worker) activeGIDFor(ctx context.Context, work string) string {
	for _, gid := range w.RPC.ActiveGIDs(ctx) {
		st, err := w.RPC.TellStatus(ctx, gid)
		if err != nil {
			continue
		}
		if st.Dir == work {
			return gid
		}
	}
	return ""
}

// hasControlFiles — остались ли .aria2-хвосты (значит качается не до конца).
func hasControlFiles(dir string) bool {
	found := false
	_ = filepath.WalkDir(dir, func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if filepath.Ext(path) == ".aria2" {
			found = true
			return filepath.SkipAll
		}
		return nil
	})
	return found
}

// finalize: разложить файлы по сериям, сделать превью, отдать заказ «готов».
func (w *Worker) finalize(ctx context.Context, o *db.Order, work string) {
	var videos []string
	_ = filepath.WalkDir(work, func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if IsVideo(path) {
			videos = append(videos, path)
		}
		return nil
	})
	if len(videos) == 0 {
		w.fail(o.ID, "медиа-файл не найден")
		return
	}

	target := PickMediaFile(videos)
	// Chromium не открывает Matroska в <video> — перекладываем в mp4 без
	// перекодирования (быстрый remux).
	if target != "" && filepath.Ext(target) == ".mkv" {
		// Старый путь запоминаем до подмены: иначе filterOut ищет уже новый
		// файл, а удалённый .mkv остаётся в списке и попадает в files заказа
		// с размером 0 — и плеер потом ищет несуществующий файл.
		old := target
		if mp4, err := media.RemuxMp4(ctx, w.Paths, old); err == nil {
			_ = os.Remove(old)
			target = mp4
			videos = append([]string{mp4}, filterOut(videos, old)...)
		} else {
			w.Log.Warn("remux mkv→mp4 не удался", "order", o.ID, "err", err)
		}
	}
	if target == "" {
		w.fail(o.ID, "медиа-файл не найден")
		return
	}

	episodes := DetectEpisodes(videos, w.Paths.Streams)
	if len(episodes) > 0 {
		target = episodes[0].Path
	}

	previewRel := ""
	if preview, err := media.EnsureOrderPreview(ctx, w.Paths, target); err == nil && preview != "" {
		if rel, err := filepath.Rel(w.Paths.Streams, preview); err == nil {
			previewRel = filepath.ToSlash(rel)
		}
	}

	filesJSON := "[]"
	if len(episodes) > 0 {
		if raw, err := json.Marshal(episodes); err == nil {
			filesJSON = string(raw)
		}
	}

	info, _ := os.Stat(target)
	size := int64(0)
	if info != nil {
		size = info.Size()
	}
	progress := 1.0
	episode := o.Episode
	if len(episodes) > 0 && episodes[0].Episode > 0 {
		episode = episodes[0].Episode
	}
	w.set(o.ID, "ready", &db.OrderInput{
		Progress: &progress, FilePath: &target, FileSize: &size,
		Preview: &previewRel, FilesRaw: &filesJSON,
	})

	// Медиа-задачи по кодекам: AAC-копия нужна только для несовместимого
	// звука, HLS — только для несовместимого видео (HEVC и пр.). Гонять
	// перекодирование «на всякий случай» для каждого файла — часы впустую.
	for _, ep := range episodesOrFile(episodes, target) {
		_ = w.Store.EnqueueJob(ctx, "preview", o.ID, ep.Path, ep.Episode)
		if media.NeedWebCopy(ctx, w.Paths, ep.Path) {
			_ = w.Store.EnqueueJob(ctx, "webcopy", o.ID, ep.Path, ep.Episode)
		}
		if w.HLS && media.NeedHLS(ctx, w.Paths, ep.Path) {
			_ = w.Store.EnqueueJob(ctx, "hls", o.ID, ep.Path, ep.Episode)
		}
	}
	w.Log.Info("заказ готов", "order", o.ID, "file", filepath.Base(target),
		"episodes", len(episodes), "bytes", size)
	_ = episode
}

// episodesOrFile — единый список файлов для задач, даже когда серии не распознаны.
func episodesOrFile(episodes []EpisodeFile, single string) []EpisodeFile {
	if len(episodes) > 0 {
		return episodes
	}
	info, _ := os.Stat(single)
	size := int64(0)
	if info != nil {
		size = info.Size()
	}
	return []EpisodeFile{{Path: single, Name: filepath.Base(single), Size: size, Episode: 1}}
}

func filterOut(list []string, drop string) []string {
	out := list[:0]
	for _, v := range list {
		if v != drop {
			out = append(out, v)
		}
	}
	return out
}

// SpawnAria2 поднимает aria2c рядом с data-сервисом (один контейнер = одна
// сущность: файлы не пересекают границу сервисов).
func SpawnAria2(ctx context.Context, binary, rpcPort, secret, logfile string) (*os.Process, error) {
	if binary == "" {
		binary = "aria2c"
	}
	args := []string{
		"--enable-rpc",
		"--rpc-listen-all=false",
		"--rpc-listen-port=" + rpcPort,
		"--rpc-secret=" + secret,
		"--console-log-level=warn",
		"--seed-time=0",
		"--max-concurrent-downloads=1",
		"--bt-save-metadata=true",
		"--summary-interval=0",
	}
	cmd := exec.CommandContext(ctx, binary, args...)
	if logfile != "" {
		if f, err := os.OpenFile(logfile, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644); err == nil {
			cmd.Stdout, cmd.Stderr = f, f
		}
	}
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("aria2c: %w", err)
	}
	return cmd.Process, nil
}
