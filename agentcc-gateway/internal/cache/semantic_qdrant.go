package cache

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// QdrantBackend provides semantic caching via Qdrant vector database.
type QdrantBackend struct {
	client     *http.Client
	baseURL    string
	collection string
	apiKey     string
	dims       int
}

// NewQdrantBackend creates a Qdrant-backed semantic cache.
func NewQdrantBackend(baseURL, collection, apiKey string, dims int, timeout time.Duration) (*QdrantBackend, error) {
	if timeout <= 0 {
		timeout = 3 * time.Second
	}
	if dims <= 0 {
		dims = 256
	}

	q := &QdrantBackend{
		client:     &http.Client{Timeout: timeout},
		baseURL:    baseURL,
		collection: collection,
		apiKey:     apiKey,
		dims:       dims,
	}

	// Ensure collection exists.
	if err := q.ensureCollection(); err != nil {
		slog.Warn("qdrant: failed to ensure collection, will retry on first use", "error", err)
	}

	return q, nil
}

var _ SemanticBackend = (*QdrantBackend)(nil)

func (q *QdrantBackend) Search(scope, text, model string) *models.ChatCompletionResponse {
	token := TextToken(text)
	nowUnix := time.Now().Unix()

	must := []map[string]interface{}{
		{
			// Tenant partition: a point written under another scope
			// (or before scoping existed) never matches.
			"key":   scopePayloadKey,
			"match": map[string]interface{}{"value": scope},
		},
		{
			"key":   "model",
			"match": map[string]interface{}{"value": model},
		},
		{
			"key":   "expires_at",
			"range": map[string]interface{}{"gt": nowUnix},
		},
		{
			"key":   textTokenPayloadKey,
			"match": map[string]interface{}{"value": token},
		},
	}

	body := map[string]interface{}{
		"vector": tokenVector(token, q.dims),
		"filter": map[string]interface{}{
			"must": must,
		},
		"limit":        1,
		"with_payload": true,
	}

	data, err := json.Marshal(body)
	if err != nil {
		return nil
	}

	req, err := http.NewRequest("POST", q.baseURL+"/collections/"+q.collection+"/points/search", bytes.NewReader(data))
	if err != nil {
		return nil
	}
	req.Header.Set("Content-Type", "application/json")
	q.setAuth(req)

	resp, err := q.client.Do(req)
	if err != nil {
		slog.Warn("qdrant search error", "error", err)
		return nil
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil
	}

	var result struct {
		Result []struct {
			Payload map[string]interface{} `json:"payload"`
		} `json:"result"`
	}
	if err := answer.Decode(resp.Body, maxSemanticResponseBytes, &result); err != nil {
		return nil
	}

	if len(result.Result) == 0 {
		return nil
	}

	hit := result.Result[0]
	if !isEntry(hit.Payload, "model", scope, model, token) {
		return nil
	}
	responseJSON, ok := hit.Payload["response"].(string)
	if !ok {
		return nil
	}

	var chatResp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(responseJSON), &chatResp); err != nil {
		return nil
	}

	return &chatResp
}

func (q *QdrantBackend) Set(scope, key, text, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || resp == nil {
		return
	}

	responseJSON, err := json.Marshal(resp)
	if err != nil {
		return
	}

	token := TextToken(text)
	expiresAt := time.Now().Add(ttl).Unix()

	payload := map[string]interface{}{
		scopePayloadKey:     scope,
		"model":             model,
		"cache_key":         key,
		"response":          string(responseJSON),
		"expires_at":        expiresAt,
		textTokenPayloadKey: token,
	}

	body := map[string]interface{}{
		"points": []map[string]interface{}{
			{
				"id":      key,
				"vector":  tokenVector(token, q.dims),
				"payload": payload,
			},
		},
	}

	data, err := json.Marshal(body)
	if err != nil {
		return
	}

	req, err := http.NewRequest("PUT", q.baseURL+"/collections/"+q.collection+"/points?wait=false", bytes.NewReader(data))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	q.setAuth(req)

	r, err := q.client.Do(req)
	if err != nil {
		slog.Warn("qdrant upsert error", "error", err)
		return
	}
	r.Body.Close()
}

func (q *QdrantBackend) Len() int {
	req, err := http.NewRequest("GET", q.baseURL+"/collections/"+q.collection, nil)
	if err != nil {
		return 0
	}
	q.setAuth(req)

	resp, err := q.client.Do(req)
	if err != nil {
		return 0
	}
	defer resp.Body.Close()

	var result struct {
		Result struct {
			PointsCount int `json:"points_count"`
		} `json:"result"`
	}
	if err := answer.Decode(resp.Body, maxSemanticResponseBytes, &result); err != nil {
		return 0
	}
	return result.Result.PointsCount
}

func (q *QdrantBackend) ensureCollection() error {
	// Check if collection exists.
	req, err := http.NewRequest("GET", q.baseURL+"/collections/"+q.collection, nil)
	if err != nil {
		return err
	}
	q.setAuth(req)

	resp, err := q.client.Do(req)
	if err != nil {
		return err
	}
	resp.Body.Close()

	if resp.StatusCode == http.StatusOK {
		q.ensureScopeIndex()
		return nil // collection exists
	}

	// Create collection.
	body := map[string]interface{}{
		"vectors": map[string]interface{}{
			"size":     q.dims,
			"distance": "Cosine",
		},
	}
	data, err := json.Marshal(body)
	if err != nil {
		return err
	}

	req, err = http.NewRequest("PUT", q.baseURL+"/collections/"+q.collection, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	q.setAuth(req)

	resp, err = q.client.Do(req)
	if err != nil {
		return err
	}
	body2, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("create collection: status %d: %s", resp.StatusCode, body2)
	}

	slog.Info("qdrant collection created", "collection", q.collection, "dims", q.dims)
	q.ensureScopeIndex()
	return nil
}

// ensureScopeIndex creates a keyword payload index on the scope field so the
// tenant filter on every search stays cheap (and works on clusters that refuse
// filters on unindexed fields). Best effort: creating an index that already
// exists is a no-op, and if this fails searches still filter, only slower or,
// under strict mode, not at all (a miss, never a cross-tenant hit).
func (q *QdrantBackend) ensureScopeIndex() {
	q.ensureKeywordIndex(scopePayloadKey)
	q.ensureKeywordIndex(textTokenPayloadKey)
}

func (q *QdrantBackend) ensureKeywordIndex(fieldName string) {
	data, err := json.Marshal(map[string]interface{}{
		"field_name":   fieldName,
		"field_schema": "keyword",
	})
	if err != nil {
		return
	}
	req, err := http.NewRequest("PUT", q.baseURL+"/collections/"+q.collection+"/index", bytes.NewReader(data))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	q.setAuth(req)
	resp, err := q.client.Do(req)
	if err != nil {
		slog.Warn("qdrant: failed to create payload index", "field", fieldName, "error", err)
		return
	}
	resp.Body.Close()
}

func (q *QdrantBackend) setAuth(req *http.Request) {
	if q.apiKey != "" {
		req.Header.Set("Api-Key", q.apiKey)
	}
}
