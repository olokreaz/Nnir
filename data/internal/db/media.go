// Зеркало тяжёлых данных в отдельной базе nnir_media.
//
// Первый шаг разделения (см. docs/ARCH-SPLIT.md): data продолжает работать на
// общей базе, но параллельно пишет всё, что относится к его домену — задачи
// скачивания и фоновые работы — в свою базу. Двойная запись даёт накопить
// данные без простоя; когда она сойдётся, чтение переключится на nnir_media,
// а зависимость от nnir_core исчезнет.
//
// Ошибки зеркала НЕ валят основной путь: пока это копия, а не источник правды.
package db

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

//go:embed media_schema.sql
var mediaSchemaSQL string

// MediaStore — владелец базы nnir_media.
type MediaStore struct {
	Pool *pgxpool.Pool
}

// OpenMedia подключается к отдельной базе и применяет её схему.
func OpenMedia(ctx context.Context, url string, maxConns int32) (*MediaStore, error) {
	pool, err := Open(ctx, url, maxConns)
	if err != nil {
		return nil, err
	}
	if _, err := pool.Exec(ctx, mediaSchemaSQL); err != nil {
		pool.Close()
		return nil, fmt.Errorf("схема nnir_media: %w", err)
	}
	return &MediaStore{Pool: pool}, nil
}

// CreateTask кладёт задачу в nnir_media (вызывается после успешной записи в orders).
func (m *MediaStore) CreateTask(ctx context.Context, o *OrderInput) error {
	if m == nil {
		return nil
	}
	status := o.Status
	if status == "" {
		status = "queued"
	}
	// files в orders — массив {label,size,rel}; в media_files его разложим по
	// строкам, но не здесь: на этапе зеркала достаточно снимка JSON.
	var files []byte
	if len(o.Files) > 0 {
		files = o.Files
	} else if o.FilesRaw != nil && *o.FilesRaw != "" {
		files = []byte(*o.FilesRaw)
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	_, err := m.Pool.Exec(ctx, `
		INSERT INTO download_tasks (id, owner_id, title_hint, source, episode, torrent_size,
			status, progress, file_path, file_size, preview, error, media_info, created_at, updated_at)
		VALUES ($1::text, COALESCE($2::text,''), COALESCE($3::text,''),
			COALESCE(NULLIF($4::text,''), NULLIF($5::text,''), ''),
			COALESCE($13::int,1), COALESCE($14::bigint,0),
			$6::text, COALESCE($7::double precision,0),
			COALESCE($8::text,''), COALESCE($9::bigint,0), COALESCE($10::text,''),
			COALESCE($11::text,''), COALESCE($12::jsonb, NULL), now(), now())
		ON CONFLICT (id) DO UPDATE SET
			owner_id = COALESCE(NULLIF(EXCLUDED.owner_id,''), download_tasks.owner_id),
			title_hint = COALESCE(NULLIF(EXCLUDED.title_hint,''), download_tasks.title_hint),
			source = COALESCE(NULLIF(EXCLUDED.source,''), download_tasks.source),
			status = EXCLUDED.status,
			progress = EXCLUDED.progress,
			file_path = COALESCE(NULLIF(EXCLUDED.file_path,''), download_tasks.file_path),
			file_size = CASE WHEN EXCLUDED.file_size > 0 THEN EXCLUDED.file_size ELSE download_tasks.file_size END,
			preview = COALESCE(NULLIF(EXCLUDED.preview,''), download_tasks.preview),
			error = EXCLUDED.error,
			episode = EXCLUDED.episode,
			torrent_size = CASE WHEN EXCLUDED.torrent_size > 0 THEN EXCLUDED.torrent_size ELSE download_tasks.torrent_size END,
			media_info = COALESCE(EXCLUDED.media_info, download_tasks.media_info),
			updated_at = now()`,
		o.ID, o.UserID, o.Title, o.Source, o.Magnet, status, o.Progress,
		o.FilePath, o.FileSize, o.Preview, o.Error, rawOrNil(files), nullableInt(o.Episode), o.TorrentSize)
	if err != nil {
		log.Printf("media-зеркало: задача %s не записана: %v", o.ID, err)
	}
	return err
}

// PatchTask переносит изменения заказа в download_tasks (только переданные поля).
func (m *MediaStore) PatchTask(ctx context.Context, id string, o *OrderInput) {
	if m == nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	_, err := m.Pool.Exec(ctx, `
		UPDATE download_tasks SET
			status      = COALESCE(NULLIF($2::text,''), status),
			progress    = COALESCE($3::double precision, progress),
			file_path   = COALESCE(NULLIF($4::text,''), file_path),
			file_size   = COALESCE($5::bigint, file_size),
			preview     = COALESCE(NULLIF($6::text,''), preview),
			error       = COALESCE($7::text, error),
			media_info  = COALESCE($8::jsonb, media_info),
			updated_at  = now(),
			completed_at = CASE WHEN COALESCE(NULLIF($2::text,''), status) = 'ready'
				THEN COALESCE(completed_at, now()) ELSE completed_at END
		WHERE id = $1::text`,
		id, o.Status, o.Progress, o.FilePath, o.FileSize, o.Preview, o.Error, o.MediaInfo)
	if err != nil {
		log.Printf("media-зеркало: задача %s не обновлена: %v", id, err)
	}
}

// EnqueueJob дублирует фоновую работу в nnir_media.
func (m *MediaStore) EnqueueJob(ctx context.Context, kind, taskID, file string, episode int) error {
	if m == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	tag, err := m.Pool.Exec(ctx, `
		INSERT INTO media_jobs (kind, task_id, file, episode, status, created_at)
		SELECT $1::text,$2::text,$3::text,$4::int,'queued',now()
		WHERE EXISTS (SELECT 1 FROM download_tasks WHERE id = $2::text)
		  AND NOT EXISTS (
			SELECT 1 FROM media_jobs WHERE kind = $1::text AND task_id = $2::text AND episode = $4::int
		  )`,
		kind, taskID, file, episode)
	if err != nil {
		log.Printf("media-зеркало: задача %s/%s не поставлена в очередь: %v", taskID, kind, err)
		return err
	}
	if tag.RowsAffected() == 0 {
		// Задания нет: либо задачи нет в download_tasks, либо работа уже стоит.
		// Возвращаем ошибку только в первом случае — дубль это норма.
		var exists bool
		_ = m.Pool.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM download_tasks WHERE id=$1::text)`, taskID).Scan(&exists)
		if !exists {
			return fmt.Errorf("задачи %s нет в nnir_media", taskID)
		}
	}
	return nil
}

// SyncFiles раскладывает снимок files из заказа в media_files.
func (m *MediaStore) SyncFiles(ctx context.Context, taskID string, raw []byte) {
	if m == nil || len(raw) == 0 {
		return
	}
	var items []struct {
		Label   string `json:"label"`
		Rel     string `json:"rel"`
		Size    int64  `json:"size"`
		Episode int    `json:"episode"`
	}
	if err := json.Unmarshal(raw, &items); err != nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	for _, it := range items {
		if it.Rel == "" {
			continue
		}
		// Размер 0 означает «файла нет» (например, удалённый после remux .mkv) —
		// такие строки не переносим, это и был баг с 404 при готовом заказе.
		if it.Size <= 0 {
			continue
		}
		_, err := m.Pool.Exec(ctx, `
			INSERT INTO media_files (task_id, rel, size, episode)
			VALUES ($1::text, $2::text, $3::bigint, $4::int)
			ON CONFLICT (task_id, rel) DO UPDATE SET size = EXCLUDED.size, episode = EXCLUDED.episode`,
			taskID, it.Rel, it.Size, it.Episode)
		if err != nil {
			log.Printf("media-зеркало: файл %s/%s не записан: %v", taskID, it.Rel, err)
		}
	}
}

// DeleteTask убирает задачу и её файлы/работы (каскад по внешним ключам).
func (m *MediaStore) DeleteTask(ctx context.Context, id string) {
	if m == nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	if _, err := m.Pool.Exec(ctx, `DELETE FROM download_tasks WHERE id = $1::text`, id); err != nil {
		log.Printf("media-зеркало: задача %s не удалена: %v", id, err)
	}
}

// TaskByID собирает заказ для стриминга из своей базы: download_tasks плюс
// media_files. Форма совпадает с orders, чтобы stream.go не пришлось менять.
func (m *MediaStore) TaskByID(ctx context.Context, id string) (*Order, error) {
	var (
		o        Order
		filePath string
		files    []byte
	)
	err := m.Pool.QueryRow(ctx, `
		SELECT id, owner_id, title_hint, episode, status, progress, file_path, file_size,
		       preview, error, media_info, created_at, updated_at
		FROM download_tasks WHERE id = $1::text`, id).
		Scan(&o.ID, &o.UserID, &o.Title, &o.Episode, &o.Status, &o.Progress, &filePath, &o.FileSize,
			&o.Preview, &o.Error, &o.MediaInfo, &o.CreatedAt, &o.UpdatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	o.FilePath = filePath

	// files[] в заказе — [{label, rel, size, episode}] с путями относительно
	// /srv/streams; ровно это лежит в media_files.
	rows, err := m.Pool.Query(ctx, `
		SELECT rel, size, episode FROM media_files WHERE task_id = $1::text ORDER BY episode, rel`, id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	type fileInfo struct {
		Label   string `json:"label"`
		Rel     string `json:"rel"`
		Size    int64  `json:"size"`
		Episode int    `json:"episode"`
	}
	list := []fileInfo{}
	for rows.Next() {
		var f fileInfo
		if err := rows.Scan(&f.Rel, &f.Size, &f.Episode); err != nil {
			return nil, err
		}
		f.Label = fmt.Sprintf("S01E%02d", f.Episode)
		list = append(list, f)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	if len(list) > 0 {
		if files, err = json.Marshal(list); err == nil {
			o.Files = files
		}
	}
	return &o, nil
}

// PutArtifact — запись артефакта в базу data (постеры, кадры, веб-копии).
func (m *MediaStore) PutArtifact(ctx context.Context, a *Artifact) error {
	if m == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	_, err := m.Pool.Exec(ctx, `
		INSERT INTO artifacts (id, kind, owner, key, path, mime, width, height, bytes, sha256, source_url, created_at)
		VALUES ($1,$2,$3,$4,$5,COALESCE($6,''),$7,$8,$9,COALESCE($10,''),COALESCE($11,''),now())
		ON CONFLICT (id) DO UPDATE SET
			path = EXCLUDED.path, mime = EXCLUDED.mime, width = EXCLUDED.width, height = EXCLUDED.height,
			bytes = EXCLUDED.bytes, sha256 = EXCLUDED.sha256, source_url = EXCLUDED.source_url`,
		a.ID, a.Kind, a.Owner, a.Key, a.Path, a.Mime, a.Width, a.Height, a.Bytes, a.SHA256, a.SourceURL)
	return err
}

// ArtifactBySHA ищет уже скачанный файл с тем же содержимым.
func (m *MediaStore) ArtifactBySHA(ctx context.Context, sha string) (*Artifact, error) {
	if m == nil {
		return nil, ErrNotFound
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	var a Artifact
	err := m.Pool.QueryRow(ctx, `
		SELECT id, kind, owner, key, path, mime, width, height, bytes, sha256, source_url
		FROM artifacts WHERE sha256 = $1 LIMIT 1`, sha).
		Scan(&a.ID, &a.Kind, &a.Owner, &a.Key, &a.Path, &a.Mime, &a.Width, &a.Height,
			&a.Bytes, &a.SHA256, &a.SourceURL)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return &a, nil
}

// PeekGet — кеш файлов торрента (не старше суток).
func (m *MediaStore) PeekGet(ctx context.Context, magnet string) ([]byte, bool, error) {
	if m == nil {
		return nil, false, nil
	}
	var raw []byte
	err := m.Pool.QueryRow(ctx,
		`SELECT peek FROM torrent_peek_cache WHERE magnet=$1 AND created_at > now() - interval '24 hours'`,
		magnet).Scan(&raw)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	return raw, true, nil
}

// PeekPut — сохранить файлы торрента в кеш.
func (m *MediaStore) PeekPut(ctx context.Context, magnet string, peek []byte) error {
	if m == nil {
		return nil
	}
	_, err := m.Pool.Exec(ctx, `
		INSERT INTO torrent_peek_cache (magnet, peek, created_at) VALUES ($1,$2::jsonb,now())
		ON CONFLICT (magnet) DO UPDATE SET peek=EXCLUDED.peek, created_at=now()`,
		magnet, string(peek))
	return err
}

// Ping — проверка, что база data отвечает (healthcheck).
func (m *MediaStore) Ping(ctx context.Context) error {
	if m == nil {
		return nil
	}
	return m.Pool.Ping(ctx)
}
