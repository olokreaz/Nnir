package api

import (
	"strconv"
	"context"
	"errors"
	"path/filepath"
	"time"

	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/media"
)

// RunJobs — воркер очереди медиа-заданий: превью, веб-копия (AAC), HLS.
// Работает внутри процесса data-сервиса; состояние задач живёт в Postgres,
// поэтому рестарт ничего не теряет (running-задачи перезапускаются вручную).
func (s *Server) RunJobs(ctx context.Context, workers int) {
	if workers < 1 {
		workers = 1
	}
	for i := 0; i < workers; i++ {
		go s.jobLoop(ctx)
	}
}

func (s *Server) jobLoop(ctx context.Context) {
	ticker := time.NewTicker(s.cfg.JobPoll)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			for {
				job, err := s.jobs.ClaimJob(ctx)
				if errors.Is(err, db.ErrNotFound) {
					break
				}
				if err != nil {
					s.log.Error("claim job", "err", err)
					break
				}
				s.runJob(ctx, job)
			}
		}
	}
}

func (s *Server) runJob(ctx context.Context, job *db.Job) {
	start := time.Now()
	var err error
	switch job.Kind {
	case "preview":
		_, err = media.EnsurePreview(ctx, s.paths, job.File)
		if err == nil {
			// Общий постер заказа — по первому файлу.
			if job.Episode <= 1 {
				_, err = media.EnsureOrderPreview(ctx, s.paths, job.File)
			}
		}
	case "webcopy":
		_, err = media.EnsureWebCopy(ctx, s.paths, job.File)
		if err == nil {
			_ = s.markMediaInfo(ctx, job, map[string]any{"webcopy": "done"})
		}
	case "hls":
		outDir := filepath.Join(filepath.Dir(job.File), "hls", strconv.Itoa(job.Episode))
		var index string
		var tracks []media.AudioTrack
		index, tracks, err = media.EnsureHLS(ctx, s.paths, job.File, outDir)
		if err == nil {
			url := "/api/stream/" + job.OrderID + "/hls/" + strconv.Itoa(job.Episode) + "/" + filepath.Base(index)
			patch := map[string]any{"hls": url}
			if len(tracks) > 0 {
				// Список дорожек — для меню «Озвучка» в плеере.
				patch["audio"] = tracks
			}
			_ = s.markMediaInfo(ctx, job, patch)
		}
	default:
		err = errors.New("неизвестный тип задания: " + job.Kind)
	}
	msg := ""
	if err != nil {
		msg = err.Error()
		s.log.Warn("job failed", "kind", job.Kind, "order", job.OrderID, "err", msg)
	} else {
		s.log.Info("job done", "kind", job.Kind, "order", job.OrderID, "ms", time.Since(start).Milliseconds())
	}
	if ferr := s.jobs.FinishJob(ctx, job.ID, msg); ferr != nil {
		s.log.Error("finish job", "err", ferr)
	}
}

// markMediaInfo сливает отметку о готовности в orders.media_info.
func (s *Server) markMediaInfo(ctx context.Context, job *db.Job, patch map[string]any) error {
	o, err := s.tasks.OrderByID(ctx, job.OrderID)
	if err != nil {
		return err
	}
	current := map[string]any{}
	if len(o.MediaInfo) > 0 {
		_ = unmarshalJSON(o.MediaInfo, &current)
	}
	entry, _ := current["episodes"].(map[string]any)
	if entry == nil {
		entry = map[string]any{}
	}
	ep := strconv.Itoa(job.Episode)
	cur, _ := entry[ep].(map[string]any)
	if cur == nil {
		cur = map[string]any{}
	}
	for k, v := range patch {
		cur[k] = v
	}
	entry[ep] = cur
	current["episodes"] = entry
	raw, err := marshalJSON(current)
	if err != nil {
		return err
	}
	return s.tasks.UpdateOrder(ctx, o.ID, &db.OrderInput{MediaInfo: &raw})
}
