// Очередь скачивания в базе nnir_media (шаг 2 разделения).
//
// Воркер теперь берёт задачи из своей базы, а не из общей orders. В nnir_core
// запись дублируется только ради UI (пока каталог и заказы читаются оттуда);
// источник правды по скачиванию — download_tasks.
package db

import (
	"context"
	"errors"
	"log"
	"path/filepath"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Tasks реализует то, что нужно торрент-воркеру, поверх nnir_media.
type Tasks struct {
	Core  *pgxpool.Pool
	Media *MediaStore
}

func NewTasks(core *pgxpool.Pool, media *MediaStore) *Tasks {
	return &Tasks{Core: core, Media: media}
}

// RequeueStale возвращает в очередь задачи, застрявшие в downloading/remuxing
// (демон aria2 перезапустился и не помнит их gid).
func (t *Tasks) RequeueStale(ctx context.Context) (int, error) {
	tag, err := t.Media.Pool.Exec(ctx, `
		UPDATE download_tasks SET status = 'queued', progress = 0, updated_at = now()
		WHERE status IN ('downloading', 'remuxing')`)
	if err != nil {
		return 0, err
	}
	// Паритет для UI: в общей базе заказ тоже не должен висеть в «качается».
	if t.Core != nil {
		if _, err := t.Core.Exec(ctx, `
			UPDATE orders SET status = 'queued', progress = 0, updated_at = now()
			WHERE status IN ('downloading', 'remuxing')`); err != nil {
			log.Printf("задачи: переочередь в nnir_core не удалась: %v", err)
		}
	}
	return int(tag.RowsAffected()), nil
}

// ClaimQueuedOrder берёт следующую задачу по приоритету (SKIP LOCKED).
func (t *Tasks) ClaimQueuedOrder(ctx context.Context) (*Order, error) {
	var (
		id       string
		owner    string
		hint     string
		source   string
		episode  int
		status   string
		progress float64
		torrent  int64
	)
	err := t.Media.Pool.QueryRow(ctx, `
		UPDATE download_tasks SET status = 'downloading', progress = 0, updated_at = now(),
			attempts = attempts + 1
		WHERE id = (
			SELECT id FROM download_tasks WHERE status = 'queued'
			ORDER BY priority DESC, created_at
			LIMIT 1 FOR UPDATE SKIP LOCKED
		)
		RETURNING id, owner_id, title_hint, source, episode, status, progress, torrent_size`).
		Scan(&id, &owner, &hint, &source, &episode, &status, &progress, &torrent)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &Order{
		ID:          id,
		UserID:      owner,
		Title:       hint,
		Episode:     episode,
		Source:      source,
		Magnet:      source,
		Status:      status,
		Progress:    progress,
		TorrentSize: torrent,
		CreatedAt:   time.Now(),
		UpdatedAt:   time.Now(),
	}, nil
}

// UpdateOrder пишет прогресс только в nnir_media: это источник правды.
// UI получает статус из задач через /internal/tasks — дублировать в nnir_core
// больше не нужно, и data не трогает чужую базу.
func (t *Tasks) UpdateOrder(ctx context.Context, id string, in *OrderInput) error {
	t.Media.PatchTask(ctx, id, in)
	return nil
}

// TasksByIDs — состояние задач для списка заказов в мозге.
func (t *Tasks) TasksByIDs(ctx context.Context, ids []string) ([]map[string]any, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	rows, err := t.Media.Pool.Query(ctx, `
		SELECT id, status, progress, file_path, file_size, preview, error, media_info, updated_at
		FROM download_tasks WHERE id = ANY($1::text[])`, ids)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []map[string]any{}
	for rows.Next() {
		var (
			id, status, filePath, preview, errText string
			progress                               float64
			size                                   int64
			mediaInfo                              []byte
			updatedAt                              time.Time
		)
		if err := rows.Scan(&id, &status, &progress, &filePath, &size, &preview, &errText, &mediaInfo, &updatedAt); err != nil {
			return nil, err
		}
		name := ""
		if filePath != "" {
			name = filepath.Base(filePath)
		}
		item := map[string]any{
			"id": id, "status": status, "progress": progress,
			"filePath": name, "fileSize": size,
			"preview": preview, "error": errText, "updatedAt": updatedAt,
		}
		if len(mediaInfo) > 0 {
			item["mediaInfo"] = mediaInfo
		}
		out = append(out, item)
	}
	return out, rows.Err()
}

// EnqueueJob ставит фоновую работу; очередь работ пока живёт в nnir_core,
// а копия пишется в nnir_media для будущего переезда.
func (t *Tasks) EnqueueJob(ctx context.Context, kind, orderID, file string, episode int) error {
	// Очередь работ тоже в nnir_media — core тут не нужен.
	return t.Media.EnqueueJob(ctx, kind, orderID, file, episode)
}

// ----------------------------- Очередь работ ------------------------------- //

// Jobs — очередь превью/вебкопий/HLS в базе nnir_media (шаг 9).
//
// Очередь работ переехала вместе со скачиванием: воркер берёт задания из
// media_jobs своей базы, а в core дублирует статус ради панели админа, пока
// она читает оттуда.
type Jobs struct {
	Core  *pgxpool.Pool
	Media *MediaStore
}

func NewJobs(core *pgxpool.Pool, media *MediaStore) *Jobs {
	return &Jobs{Core: core, Media: media}
}

// ClaimJob берёт одно задание из очереди (SKIP LOCKED — воркеры не дерутся).
func (j *Jobs) ClaimJob(ctx context.Context) (*Job, error) {
	var (
		id       int64
		kind     string
		taskID   string
		file     string
		episode  int
		attempts int
	)
	err := j.Media.Pool.QueryRow(ctx, `
		UPDATE media_jobs SET status='running', started_at=now(), attempts=attempts+1
		WHERE id = (
			SELECT id FROM media_jobs WHERE status='queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
		)
		RETURNING id, kind, task_id, file, episode, attempts`).
		Scan(&id, &kind, &taskID, &file, &episode, &attempts)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &Job{ID: id, Kind: kind, OrderID: taskID, File: file, Episode: episode, Attempts: attempts}, nil
}

// FinishJob закрывает задание в nnir_media и повторяет статус в core.
func (j *Jobs) FinishJob(ctx context.Context, id int64, jobErr string) error {
	status := "done"
	if jobErr != "" {
		status = "error"
	}
	_, err := j.Media.Pool.Exec(ctx, `
		UPDATE media_jobs SET status=$2, error=$3, finished_at=now() WHERE id=$1`,
		id, status, jobErr)
	return err
}

// EnqueueJob ставит работу в очередь nnir_media.
//
// Копию в nnir_core больше не пишем: её UNIQUE (kind, order_id, file) не даёт
// поставить одну и ту же копию файла на разные серии, а читает очередь теперь
// только /internal/stats — уже из этой базы.
func (j *Jobs) EnqueueJob(ctx context.Context, kind, orderID, file string, episode int) error {
	return j.Media.EnqueueJob(ctx, kind, orderID, file, episode)
}

// JobCounts — состояние очереди в nnir_media (источник правды после шага 9).
func (j *Jobs) JobCounts(ctx context.Context) (int, int, int, error) {
	var queued, running, failed int
	err := j.Media.Pool.QueryRow(ctx, `
		SELECT
		  (SELECT COUNT(*) FROM media_jobs WHERE status='queued'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status='running'),
		  (SELECT COUNT(*) FROM media_jobs WHERE status='error')`).Scan(&queued, &running, &failed)
	return queued, running, failed, err
}

// OrderByID — заказ для стриминга из собственной базы (шаг 11).
func (t *Tasks) OrderByID(ctx context.Context, id string) (*Order, error) {
	return t.Media.TaskByID(ctx, id)
}

// CreateTask — новая задача прямо в nnir_media (админский upload и ручные заказы).
func (t *Tasks) CreateTask(ctx context.Context, o *OrderInput) error {
	if err := t.Media.CreateTask(ctx, o); err != nil {
		return err
	}
	var files []byte
	if len(o.Files) > 0 {
		files = o.Files
	} else if o.FilesRaw != nil && *o.FilesRaw != "" {
		files = []byte(*o.FilesRaw)
	}
	t.Media.SyncFiles(ctx, o.ID, files)
	return nil
}

// DeleteTask убирает задачу из nnir_media. Строку заказа в nnir_core удаляет
// мозг — это его домен; data только прекращает качать и хранить файлы.
func (t *Tasks) DeleteTask(ctx context.Context, id string) error {
	t.Media.DeleteTask(ctx, id)
	return nil
}
