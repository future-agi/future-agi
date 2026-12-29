package cache

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// WeaviateBackend provides semantic caching via Weaviate vector database.
type WeaviateBackend struct {
	client    *http.Client
	baseURL   string
	className string
	apiKey    string
	dims      int
}

// NewWeaviateBackend creates a Weaviate-backed semantic cache.
func NewWeaviateBackend(baseURL, className, apiKey string, dims int, timeout time.Duration) (*WeaviateBackend, error) {
	if timeout <= 0 {
		timeout = 3 * time.Second
	}
	if dims <= 0 {
		dims = 256
	}
	if className == "" {
		className = "AgentccSemanticCache"
	}

	w := &WeaviateBackend{
		client:    &http.Client{Timeout: timeout},
		baseURL:   baseURL,
		className: className,
		apiKey:    apiKey,
		dims:      dims,
	}

	// Ensure schema class exists.
	w.ensureClass()
	return w, nil
}

var _ SemanticBackend = (*WeaviateBackend)(nil)

func (w *WeaviateBackend) Search(scope, text, model string) *models.ChatCompletionResponse {
	token := TextToken(text)
	nowUnix := time.Now().Unix()

	operands := `
							{path: ["` + scopePayloadKey + `"], operator: Equal, valueText: ` + graphqlString(scope) + `},
							{path: ["model_name"], operator: Equal, valueText: ` + graphqlString(model) + `},
							{path: ["expires_at"], operator: GreaterThan, valueInt: ` + intStr(nowUnix) + `},
							{path: ["` + textTokenPayloadKey + `"], operator: Equal, valueText: ` + graphqlString(token) + `}`

	// GraphQL nearVector query with where filter. String values go in as
	// quoted literals (graphqlString): model is caller input, and a raw value
	// could close its operand and rewrite the clause, the scope filter
	// included.
	gql := map[string]interface{}{
		"query": `{
			Get {
				` + w.className + `(
					nearVector: {vector: ` + vectorJSON(tokenVector(token, w.dims)) + `}
					where: {
						operator: And
						operands: [` + operands + `
						]
					}
					limit: 1
				) {
					response_json
					model_name
					` + scopePayloadKey + `
					` + textTokenPayloadKey + `
				}
			}
		}`,
	}

	data, err := json.Marshal(gql)
	if err != nil {
		return nil
	}

	req, err := http.NewRequest("POST", w.baseURL+"/v1/graphql", bytes.NewReader(data))
	if err != nil {
		return nil
	}
	req.Header.Set("Content-Type", "application/json")
	w.setAuth(req)

	resp, err := w.client.Do(req)
	if err != nil {
		slog.Warn("weaviate search error", "error", err)
		return nil
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil
	}

	var result struct {
		Data struct {
			Get map[string][]map[string]interface{} `json:"Get"`
		} `json:"data"`
	}
	if err := answer.Decode(resp.Body, maxSemanticResponseBytes, &result); err != nil {
		return nil
	}

	items := result.Data.Get[w.className]
	if len(items) == 0 {
		return nil
	}

	hit := items[0]
	if !isEntry(hit, "model_name", scope, model, token) {
		return nil
	}
	responseJSON, ok := hit["response_json"].(string)
	if !ok {
		return nil
	}
	var chatResp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(responseJSON), &chatResp); err != nil {
		return nil
	}

	return &chatResp
}

func (w *WeaviateBackend) Set(scope, key, text, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || resp == nil {
		return
	}

	responseJSON, err := json.Marshal(resp)
	if err != nil {
		return
	}

	token := TextToken(text)
	expiresAt := time.Now().Add(ttl).Unix()

	props := map[string]interface{}{
		scopePayloadKey:     scope,
		"cache_key":         key,
		"model_name":        model,
		"response_json":     string(responseJSON),
		"expires_at":        expiresAt,
		textTokenPayloadKey: token,
	}

	body := map[string]interface{}{
		"class":      w.className,
		"vector":     tokenVector(token, w.dims),
		"properties": props,
	}

	data, err := json.Marshal(body)
	if err != nil {
		return
	}

	req, err := http.NewRequest("POST", w.baseURL+"/v1/objects", bytes.NewReader(data))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	w.setAuth(req)

	r, err := w.client.Do(req)
	if err != nil {
		slog.Warn("weaviate upsert error", "error", err)
		return
	}
	r.Body.Close()
}

func (w *WeaviateBackend) Len() int {
	gql := map[string]interface{}{
		"query": `{ Aggregate { ` + w.className + ` { meta { count } } } }`,
	}
	data, _ := json.Marshal(gql)

	req, _ := http.NewRequest("POST", w.baseURL+"/v1/graphql", bytes.NewReader(data))
	if req == nil {
		return 0
	}
	req.Header.Set("Content-Type", "application/json")
	w.setAuth(req)

	resp, err := w.client.Do(req)
	if err != nil {
		return 0
	}
	defer resp.Body.Close()

	var result struct {
		Data struct {
			Aggregate map[string][]struct {
				Meta struct {
					Count int `json:"count"`
				} `json:"meta"`
			} `json:"Aggregate"`
		} `json:"data"`
	}
	_ = answer.Decode(resp.Body, maxSemanticResponseBytes, &result)
	items := result.Data.Aggregate[w.className]
	if len(items) > 0 {
		return items[0].Meta.Count
	}
	return 0
}

func (w *WeaviateBackend) ensureClass() {
	// Check if class exists.
	req, _ := http.NewRequest("GET", w.baseURL+"/v1/schema/"+w.className, nil)
	if req == nil {
		return
	}
	w.setAuth(req)
	resp, err := w.client.Do(req)
	if err != nil {
		return
	}
	resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		w.ensureScopeProperty()
		return
	}

	// Create class.
	schema := map[string]interface{}{
		"class":      w.className,
		"vectorizer": "none",
		"properties": []map[string]interface{}{
			scopeProperty(),
			textTokenProperty(),
			{"name": "cache_key", "dataType": []string{"text"}},
			{"name": "model_name", "dataType": []string{"text"}},
			{"name": "response_json", "dataType": []string{"text"}},
			{"name": "expires_at", "dataType": []string{"int"}},
		},
	}
	data, _ := json.Marshal(schema)
	req, _ = http.NewRequest("POST", w.baseURL+"/v1/schema", bytes.NewReader(data))
	if req == nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	w.setAuth(req)

	resp, err = w.client.Do(req)
	if err != nil {
		slog.Warn("weaviate create class error", "error", err)
		return
	}
	resp.Body.Close()
	slog.Info("weaviate class created", "class", w.className)
}

// scopeProperty is the schema for the tenant-partition property. Field
// tokenization makes Equal an exact whole-value match; the scope tokens are
// alphanumeric anyway, so even a word-tokenized property created by
// auto-schema matches exactly.
func scopeProperty() map[string]interface{} {
	return map[string]interface{}{
		"name":         scopePayloadKey,
		"dataType":     []string{"text"},
		"tokenization": "field",
	}
}

// ensureScopeProperty adds the scope property to a class created before
// scoping existed. Best effort: Weaviate answers 422 when the property is
// already there. If it is missing and cannot be added, searches filtering on
// it fail, Search returns nil, and the semantic layer misses; it never serves
// an unscoped entry.
func textTokenProperty() map[string]interface{} {
	return map[string]interface{}{
		"name":         textTokenPayloadKey,
		"dataType":     []string{"text"},
		"tokenization": "field",
	}
}

func (w *WeaviateBackend) ensureScopeProperty() {
	w.ensureProperty(scopeProperty())
	w.ensureProperty(textTokenProperty())
}

func (w *WeaviateBackend) ensureProperty(prop map[string]interface{}) {
	data, err := json.Marshal(prop)
	if err != nil {
		return
	}
	req, err := http.NewRequest("POST", w.baseURL+"/v1/schema/"+w.className+"/properties", bytes.NewReader(data))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	w.setAuth(req)
	resp, err := w.client.Do(req)
	if err != nil {
		slog.Warn("weaviate: failed to add schema property", "class", w.className, "property", prop["name"], "error", err)
		return
	}
	resp.Body.Close()
}

func (w *WeaviateBackend) setAuth(req *http.Request) {
	if w.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+w.apiKey)
	}
}

// Helper functions for building GraphQL queries.
func vectorJSON(v []float32) string {
	data, _ := json.Marshal(v)
	return string(data)
}

// graphqlString renders s as a GraphQL string literal. GraphQL string escapes
// are JSON's (\", \\, \n, \uXXXX, ...), so a JSON-encoded string is a valid
// literal that cannot terminate early.
func graphqlString(s string) string {
	data, err := json.Marshal(s)
	if err != nil {
		return `""`
	}
	return string(data)
}

func intStr(n int64) string {
	return json.Number(fmt.Sprintf("%d", n)).String()
}
