package cache

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// PineconeBackend provides semantic caching via Pinecone vector database.
type PineconeBackend struct {
	client  *http.Client
	baseURL string // e.g. "https://index-name-projectid.svc.environment.pinecone.io"
	apiKey  string
	dims    int
}

// NewPineconeBackend creates a Pinecone-backed semantic cache.
func NewPineconeBackend(baseURL, apiKey string, dims int, timeout time.Duration) (*PineconeBackend, error) {
	if timeout <= 0 {
		timeout = 3 * time.Second
	}
	if dims <= 0 {
		dims = 256
	}

	return &PineconeBackend{
		client:  &http.Client{Timeout: timeout},
		baseURL: baseURL,
		apiKey:  apiKey,
		dims:    dims,
	}, nil
}

var _ SemanticBackend = (*PineconeBackend)(nil)

func (p *PineconeBackend) Search(scope, text, model string) *models.ChatCompletionResponse {
	token := TextToken(text)
	nowUnix := time.Now().Unix()

	filter := map[string]interface{}{
		// Tenant partition: a vector written under another scope (or
		// before scoping existed) never matches.
		scopePayloadKey: map[string]interface{}{
			"$eq": scope,
		},
		"model": map[string]interface{}{
			"$eq": model,
		},
		"expires_at": map[string]interface{}{
			"$gt": nowUnix,
		},
		textTokenPayloadKey: map[string]interface{}{
			"$eq": token,
		},
	}

	body := map[string]interface{}{
		"vector":          tokenVector(token, p.dims),
		"topK":            1,
		"includeMetadata": true,
		"filter":          filter,
	}

	data, err := json.Marshal(body)
	if err != nil {
		return nil
	}

	req, err := http.NewRequest("POST", p.baseURL+"/query", bytes.NewReader(data))
	if err != nil {
		return nil
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Api-Key", p.apiKey)

	resp, err := p.client.Do(req)
	if err != nil {
		slog.Warn("pinecone search error", "error", err)
		return nil
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil
	}

	var result struct {
		Matches []struct {
			Metadata map[string]interface{} `json:"metadata"`
		} `json:"matches"`
	}
	if err := answer.Decode(resp.Body, maxSemanticResponseBytes, &result); err != nil {
		return nil
	}

	if len(result.Matches) == 0 {
		return nil
	}

	hit := result.Matches[0]
	if !isEntry(hit.Metadata, "model", scope, model, token) {
		return nil
	}
	responseJSON, ok := hit.Metadata["response"].(string)
	if !ok {
		return nil
	}

	var chatResp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(responseJSON), &chatResp); err != nil {
		return nil
	}

	return &chatResp
}

func (p *PineconeBackend) Set(scope, key, text, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || resp == nil {
		return
	}

	responseJSON, err := json.Marshal(resp)
	if err != nil {
		return
	}

	token := TextToken(text)
	expiresAt := time.Now().Add(ttl).Unix()

	metadata := map[string]interface{}{
		scopePayloadKey:     scope,
		"model":             model,
		"cache_key":         key,
		"response":          string(responseJSON),
		"expires_at":        expiresAt,
		textTokenPayloadKey: token,
	}

	body := map[string]interface{}{
		"vectors": []map[string]interface{}{
			{
				"id":       key,
				"values":   tokenVector(token, p.dims),
				"metadata": metadata,
			},
		},
	}

	data, err := json.Marshal(body)
	if err != nil {
		return
	}

	req, err := http.NewRequest("POST", p.baseURL+"/vectors/upsert", bytes.NewReader(data))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Api-Key", p.apiKey)

	r, err := p.client.Do(req)
	if err != nil {
		slog.Warn("pinecone upsert error", "error", err)
		return
	}
	r.Body.Close()
}

func (p *PineconeBackend) Len() int {
	req, _ := http.NewRequest("GET", p.baseURL+"/describe_index_stats", nil)
	if req == nil {
		return 0
	}
	req.Header.Set("Api-Key", p.apiKey)

	resp, err := p.client.Do(req)
	if err != nil {
		return 0
	}
	defer resp.Body.Close()

	var result struct {
		TotalVectorCount int `json:"totalVectorCount"`
	}
	_ = answer.Decode(resp.Body, maxSemanticResponseBytes, &result)
	return result.TotalVectorCount
}
