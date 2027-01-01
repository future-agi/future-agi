package cache

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	defaultTrajectDBURL      = "http://trajectdb:4318"
	defaultTrajectDBDatabase = "default"
	defaultTrajectDBTable    = "agentcc_semantic_cache"
	defaultTrajectDBTimeout  = 3 * time.Second
	maxTrajectDBResponse     = 16 << 20
)

var trajectDBIdentifier = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

// TrajectDBBackend stores the gateway L2 cache in TrajectDB's ClickHouse HTTP
// endpoint. It deliberately uses the endpoint directly because the generic Go
// SDK does not support ClickHouse named parameters or JSONEachRow inserts.
type TrajectDBBackend struct {
	client   *http.Client
	baseURL  string
	apiKey   string
	database string
	table    string
	timeout  time.Duration
	version  atomic.Int64
}

var _ SemanticBackend = (*TrajectDBBackend)(nil)

// NewTrajectDBBackend creates the cache table if it does not already exist.
func NewTrajectDBBackend(baseURL, database, table, apiKey string, timeout time.Duration) (*TrajectDBBackend, error) {
	if strings.TrimSpace(baseURL) == "" {
		baseURL = defaultTrajectDBURL
	}
	baseURL = strings.TrimRight(strings.TrimSpace(baseURL), "/")
	u, err := url.Parse(baseURL)
	if err != nil || u.Scheme != "http" && u.Scheme != "https" || u.Host == "" {
		return nil, fmt.Errorf("invalid TrajectDB URL")
	}
	if strings.TrimSpace(database) == "" {
		database = defaultTrajectDBDatabase
	}
	if strings.TrimSpace(table) == "" {
		table = defaultTrajectDBTable
	}
	if !trajectDBIdentifier.MatchString(database) || !trajectDBIdentifier.MatchString(table) {
		return nil, fmt.Errorf("invalid TrajectDB database or table identifier")
	}
	if timeout <= 0 {
		timeout = defaultTrajectDBTimeout
	}

	b := &TrajectDBBackend{
		client:   &http.Client{Timeout: timeout},
		baseURL:  baseURL,
		apiKey:   apiKey,
		database: database,
		table:    table,
		timeout:  timeout,
	}
	if err := b.ensureTable(); err != nil {
		return nil, fmt.Errorf("create TrajectDB semantic cache table: %w", err)
	}
	return b, nil
}

// Search returns an unexpired entry whose scope, request partition, and text
// token all match. Named parameters keep caller-controlled strings out of SQL.
func (b *TrajectDBBackend) Search(scope, text, model string) *models.ChatCompletionResponse {
	token := TextToken(text)
	query := fmt.Sprintf(`SELECT cache_scope, model, cache_entity_sig, response_json
FROM %s
WHERE cache_scope = {scope:String}
  AND model = {model:String}
  AND cache_entity_sig = {token:String}
  AND expires_at > {now_unix:Int64}
  AND is_deleted = 0
LIMIT 1 FORMAT JSONCompact`, b.table)
	rows, err := b.queryRows(query, map[string]string{
		"scope":    scope,
		"model":    model,
		"token":    token,
		"now_unix": strconv.FormatInt(time.Now().Unix(), 10),
	})
	if err != nil || len(rows) == 0 || len(rows[0]) < 4 {
		return nil
	}

	values := rows[0]
	var gotScope, gotModel, gotToken, responseJSON string
	if json.Unmarshal(values[0], &gotScope) != nil ||
		json.Unmarshal(values[1], &gotModel) != nil ||
		json.Unmarshal(values[2], &gotToken) != nil ||
		json.Unmarshal(values[3], &responseJSON) != nil {
		return nil
	}
	if !isEntry(map[string]interface{}{
		scopePayloadKey:     gotScope,
		"model":             gotModel,
		textTokenPayloadKey: gotToken,
	}, "model", scope, model, token) {
		return nil
	}
	var response models.ChatCompletionResponse
	if json.Unmarshal([]byte(responseJSON), &response) != nil {
		return nil
	}
	return &response
}

// Set appends a live cache row. ReplacingMergeTree chooses the greatest
// process-wide version for a (scope, model, token) key. The entry_id field
// remains in JSON rows for compatibility with installations created by the
// older gateway DDL. The canonical schema does not include it in the table or
// sort key.
func (b *TrajectDBBackend) Set(scope, key, text, model string, response *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || response == nil {
		return
	}
	responseJSON, err := json.Marshal(response)
	if err != nil {
		return
	}
	expiresAt := time.Now().Add(ttl).Unix()
	row := b.row(scope, key, TextToken(text), model, string(responseJSON), expiresAt, 0)
	if err := b.insert(row); err != nil {
		return
	}
}

// Delete appends a tombstone for the logical cache key. The method is exposed
// on the concrete backend for lifecycle jobs and integration tests.
func (b *TrajectDBBackend) Delete(scope, key, text, model string) error {
	now := time.Now().Unix()
	return b.insert(b.row(scope, key, TextToken(text), model, "", now, 1))
}

// Compact runs the explicit cleanup required by TrajectDB custom-table TTLs.
func (b *TrajectDBBackend) Compact() error {
	_, err := b.exec(fmt.Sprintf("OPTIMIZE TABLE %s FINAL CLEANUP", b.table), nil, nil)
	return err
}

func (b *TrajectDBBackend) Len() int {
	query := fmt.Sprintf(`SELECT count()
FROM %s
WHERE expires_at > {now_unix:Int64}
  AND is_deleted = 0
FORMAT JSONCompact`, b.table)
	rows, err := b.queryRows(query, map[string]string{
		"now_unix": strconv.FormatInt(time.Now().Unix(), 10),
	})
	if err != nil || len(rows) == 0 || len(rows[0]) == 0 {
		return 0
	}
	var count int64
	if err := json.Unmarshal(rows[0][0], &count); err != nil {
		var quoted string
		if json.Unmarshal(rows[0][0], &quoted) != nil {
			return 0
		}
		count, err = strconv.ParseInt(quoted, 10, 64)
		if err != nil {
			return 0
		}
	}
	if count < 0 {
		return 0
	}
	if count > int64(^uint(0)>>1) {
		return int(^uint(0) >> 1)
	}
	return int(count)
}

func (b *TrajectDBBackend) row(scope, key, token, model, response string, expiresAt int64, deleted uint8) map[string]interface{} {
	expiresAtDT := time.Unix(expiresAt, 0).UTC().Format("2006-01-02 15:04:05")
	return map[string]interface{}{
		"cache_scope":      scope,
		"model":            model,
		"cache_entity_sig": token,
		"entry_id":         key,
		"cache_key":        key,
		"response_json":    response,
		"expires_at":       expiresAt,
		"expires_at_dt":    expiresAtDT,
		"embedding":        nil,
		"_version":         b.nextVersion(),
		"is_deleted":       deleted,
	}
}

func (b *TrajectDBBackend) nextVersion() int64 {
	for {
		now := time.Now().UnixNano()
		prev := b.version.Load()
		if now <= prev {
			now = prev + 1
		}
		if b.version.CompareAndSwap(prev, now) {
			return now
		}
	}
}

func (b *TrajectDBBackend) ensureTable() error {
	_, err := b.exec(fmt.Sprintf(`CREATE TABLE IF NOT EXISTS %s (
    cache_scope      String,
    model            String,
    cache_entity_sig String,
    cache_key        String,
    response_json    String,
    expires_at       Int64,
    expires_at_dt    DateTime,
    embedding        Nullable(Vector(256)),
    _version         Int64,
    is_deleted       UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version)
ORDER BY (cache_scope, model, cache_entity_sig)
TTL expires_at_dt DELETE
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1`, b.table), nil, nil)
	return err
}

func (b *TrajectDBBackend) insert(row map[string]interface{}) error {
	body, err := json.Marshal(row)
	if err != nil {
		return err
	}
	body = append(body, '\n')
	query := fmt.Sprintf("INSERT INTO %s FORMAT JSONEachRow", b.table)
	_, err = b.exec(query, nil, body)
	return err
}

func (b *TrajectDBBackend) queryRows(query string, params map[string]string) ([][]json.RawMessage, error) {
	body, err := b.exec(query, params, nil)
	if err != nil {
		return nil, err
	}
	var rows [][]json.RawMessage
	if err := answer.Unmarshal(context.Background(), body, &rows); err == nil {
		return rows, nil
	}
	var envelope struct {
		Data [][]json.RawMessage `json:"data"`
	}
	if err := answer.Unmarshal(context.Background(), body, &envelope); err != nil {
		return nil, err
	}
	return envelope.Data, nil
}

func (b *TrajectDBBackend) exec(query string, params map[string]string, body []byte) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), b.timeout)
	defer cancel()
	u, err := url.Parse(b.baseURL + "/")
	if err != nil {
		return nil, err
	}
	q := u.Query()
	q.Set("database", b.database)
	q.Set("query", query)
	for name, value := range params {
		q.Set("param_"+name, value)
	}
	if strings.HasPrefix(strings.TrimSpace(query), "SELECT") {
		q.Set("readonly", "2")
		q.Set("default_format", "JSONCompact")
	}
	u.RawQuery = q.Encode()

	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), reader)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/jsonEachRow")
	}
	req.Header.Set("X-ClickHouse-Database", b.database)
	if b.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+b.apiKey)
	}
	resp, err := b.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	result, readErr := answer.Read(ctx, resp, maxTrajectDBResponse+1)
	if readErr != nil {
		return nil, readErr
	}
	if len(result) > maxTrajectDBResponse {
		return nil, fmt.Errorf("TrajectDB response exceeds %d bytes", maxTrajectDBResponse)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("TrajectDB HTTP status %d", resp.StatusCode)
	}
	return result, nil
}
