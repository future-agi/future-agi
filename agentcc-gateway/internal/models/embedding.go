package models

import "encoding/json"

// EmbeddingRequest represents an OpenAI-compatible embedding request.
type EmbeddingRequest struct {
	Model          string          `json:"model"`
	Input          json.RawMessage `json:"input"`                     // string or []string
	EncodingFormat string          `json:"encoding_format,omitempty"` // "float" | "base64"
	Dimensions     *int            `json:"dimensions,omitempty"`
	User           string          `json:"user,omitempty"`
	// InputType is what the input is embedded for (EmbeddingInputType*),
	// sent per request as Cohere's input_type or Gemini's task_type. Empty
	// keeps the provider's default.
	InputType string `json:"input_type,omitempty"`
}

// The embedding input types a request may name (plan V8a).
const (
	EmbeddingInputTypeQuery          = "query"
	EmbeddingInputTypeDocument       = "document"
	EmbeddingInputTypeClassification = "classification"
	EmbeddingInputTypeClustering     = "clustering"
)

// ValidEmbeddingInputType reports whether t is one of the input types a
// request may name.
func ValidEmbeddingInputType(t string) bool {
	switch t {
	case EmbeddingInputTypeQuery, EmbeddingInputTypeDocument, EmbeddingInputTypeClassification, EmbeddingInputTypeClustering:
		return true
	}
	return false
}

// EmbeddingResponse represents an OpenAI-compatible embedding response.
type EmbeddingResponse struct {
	Object string          `json:"object"` // "list"
	Data   []EmbeddingData `json:"data"`
	Model  string          `json:"model"`
	Usage  *EmbeddingUsage `json:"usage"`
}

// EmbeddingData is a single embedding result.
type EmbeddingData struct {
	Object    string          `json:"object"` // "embedding"
	Index     int             `json:"index"`
	Embedding json.RawMessage `json:"embedding"` // []float64 or base64 string
}

// EmbeddingUsage tracks token usage for embedding requests. Extra preserves
// unknown fields (such as provider-reported cost / is_byok / cost_details).
type EmbeddingUsage struct {
	PromptTokens int                        `json:"prompt_tokens"`
	TotalTokens  int                        `json:"total_tokens"`
	Extra        map[string]json.RawMessage `json:"-"`
}

// UnmarshalJSON preserves unknown usage fields such as vendor-reported cost.
func (u *EmbeddingUsage) UnmarshalJSON(data []byte) error {
	type alias EmbeddingUsage
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	var a alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*u = EmbeddingUsage(a)
	delete(raw, "prompt_tokens")
	delete(raw, "total_tokens")
	if len(raw) > 0 {
		u.Extra = raw
	}
	return nil
}

// MarshalJSON re-emits known usage fields alongside preserved extras.
func (u EmbeddingUsage) MarshalJSON() ([]byte, error) {
	if len(u.Extra) == 0 {
		type alias EmbeddingUsage
		return json.Marshal(alias(u))
	}
	out := make(map[string]any, len(u.Extra)+2)
	for k, v := range u.Extra {
		out[k] = v
	}
	out["prompt_tokens"] = u.PromptTokens
	out["total_tokens"] = u.TotalTokens
	return json.Marshal(out)
}

// ReportedCostExtra returns vendor-reported extra fields (e.g. cost) when present.
func (u *EmbeddingUsage) ReportedCostExtra() map[string]json.RawMessage {
	if u == nil || len(u.Extra) == 0 {
		return nil
	}
	return u.Extra
}
