// Package torrent — торрент-движок data-сервиса.
//
// Файлы принадлежат данным, поэтому и качает их data: aria2c живёт в том же
// контейнере (порт 6801, secret из конфига), а «мозг» только ищет раздачу и
// создаёт заказ. Так api не нужен ни один вольюм — его можно ставить на другой
// сервер, не теряя доступ к файлам.
package torrent

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

// RPC — клиент aria2 JSON-RPC.
type RPC struct {
	URL    string
	Secret string
	HTTP   *http.Client
}

func NewRPC(url, secret string) *RPC {
	return &RPC{URL: url, Secret: secret, HTTP: &http.Client{Timeout: 15 * time.Second}}
}

func (r *RPC) call(ctx context.Context, method string, params ...any) (json.RawMessage, error) {
	if r.Secret != "" {
		params = append([]any{"token:" + r.Secret}, params...)
	}
	body, err := json.Marshal(map[string]any{
		"jsonrpc": "2.0", "id": "nnir", "method": method, "params": params,
	})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, r.URL, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := r.HTTP.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var parsed struct {
		Result json.RawMessage `json:"result"`
		Error  *struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&parsed); err != nil {
		return nil, err
	}
	if parsed.Error != nil {
		return nil, fmt.Errorf("aria2: %s", parsed.Error.Message)
	}
	return parsed.Result, nil
}

// PublicTrackers — живые публичные трекеры: у magnet-ов rutor свои часто мёртвые,
// без подмешивания метаданные не приходят.
var PublicTrackers = []string{
	"udp://tracker.opentrackr.org:1337/announce",
	"udp://open.stealth.si:80/announce",
	"udp://tracker.torrent.eu.org:451/announce",
	"udp://tracker.openbittorrent.com:6969/announce",
	"udp://open.dstud.io:6969/announce",
	"udp://tracker.dler.org:6969/announce",
	"https://tracker.moeblog.cn:443/announce",
}

func trackerList() string {
	out := ""
	for i, t := range PublicTrackers {
		if i > 0 {
			out += ","
		}
		out += t
	}
	return out
}

// Status — ответ aria2.tellStatus (нужные поля).
type Status struct {
	GID             string `json:"gid"`
	Status          string `json:"status"`
	Dir             string `json:"dir"`
	TotalLength     string `json:"totalLength"`
	CompletedLength string `json:"completedLength"`
	ErrorMessage    string `json:"errorMessage"`
}

// AddMagnet запускает загрузку magnet-а в каталог dir.
func (r *RPC) AddMagnet(ctx context.Context, magnet, dir string) (string, error) {
	raw, err := r.call(ctx, "aria2.addUri", []string{magnet}, map[string]string{
		"dir":                       dir,
		"seed-time":                 "0",
		"max-connection-per-server": "16",
		"split":                     "16",
		"file-allocation":           "none",
		"bt-tracker":                trackerList(),
	})
	if err != nil {
		return "", err
	}
	var gid string
	if err := json.Unmarshal(raw, &gid); err != nil {
		return "", err
	}
	return gid, nil
}

// AddMetadataOnly качает только .torrent (для «заглянуть в раздачу»).
func (r *RPC) AddMetadataOnly(ctx context.Context, magnet, dir string) (string, error) {
	raw, err := r.call(ctx, "aria2.addUri", []string{magnet}, map[string]string{
		"dir":                       dir,
		"bt-metadata-only":          "true",
		"bt-save-metadata":          "true",
		"seed-time":                 "0",
		"file-allocation":           "none",
		"max-connection-per-server": "16",
		"split":                     "16",
		"bt-tracker":                trackerList(),
	})
	if err != nil {
		return "", err
	}
	var gid string
	if err := json.Unmarshal(raw, &gid); err != nil {
		return "", err
	}
	return gid, nil
}

func (r *RPC) TellStatus(ctx context.Context, gid string) (Status, error) {
	raw, err := r.call(ctx, "aria2.tellStatus", gid)
	if err != nil {
		return Status{}, err
	}
	var st Status
	err = json.Unmarshal(raw, &st)
	return st, err
}

// ActiveGIDs — gid активных загрузок (нужно, когда метаданные завершились
// отдельным gid, а данные качаются другим).
func (r *RPC) ActiveGIDs(ctx context.Context) []string {
	raw, err := r.call(ctx, "aria2.tellActive")
	if err != nil {
		return nil
	}
	var items []Status
	if err := json.Unmarshal(raw, &items); err != nil {
		return nil
	}
	out := make([]string, 0, len(items))
	for _, it := range items {
		if it.GID != "" {
			out = append(out, it.GID)
		}
	}
	return out
}

func (r *RPC) Remove(ctx context.Context, gid string) {
	if gid == "" {
		return
	}
	_, _ = r.call(ctx, "aria2.remove", gid)
	_, _ = r.call(ctx, "aria2.removeDownloadResult", gid)
}

// Alive — отвечает ли демон (для readiness и понятной ошибки в заказе).
func (r *RPC) Alive(ctx context.Context) bool {
	_, err := r.call(ctx, "aria2.getVersion")
	return err == nil
}
