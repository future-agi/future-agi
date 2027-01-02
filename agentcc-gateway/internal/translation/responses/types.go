package responses

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// KnownRequestFields returns the JSON keys POST /v1/responses defines, so
// gateway routing controls and caller additions can be distinguished from
// spec fields. Derived from responsesRequest so it cannot drift from it.
var KnownRequestFields = sync.OnceValue(func() map[string]struct{} {
	return models.JSONFieldNames(responsesRequest{})
})

func randomID(prefix string) string {
	var b [12]byte
	_, _ = rand.Read(b[:])
	return prefix + hex.EncodeToString(b[:])
}

// ── Inbound Request Wire Types ───────────────────────────────────────────────

type responsesRequest struct {
	Model              string                    `json:"model"`
	Input              json.RawMessage           `json:"input"`
	Instructions       string                    `json:"instructions,omitempty"`
	Tools              []json.RawMessage         `json:"tools,omitempty"`
	ToolChoice         json.RawMessage           `json:"tool_choice,omitempty"`
	ParallelToolCalls  *bool                     `json:"parallel_tool_calls,omitempty"`
	Temperature        *float64                  `json:"temperature,omitempty"`
	TopP               *float64                  `json:"top_p,omitempty"`
	MaxOutputTokens    *int                      `json:"max_output_tokens,omitempty"`
	Stream             bool                      `json:"stream,omitempty"`
	Store              *bool                     `json:"store,omitempty"`
	Background         *bool                     `json:"background,omitempty"`
	PreviousResponseID string                    `json:"previous_response_id,omitempty"`
	Conversation       json.RawMessage           `json:"conversation,omitempty"`
	Prompt             json.RawMessage           `json:"prompt,omitempty"`
	Text               *responsesTextConfig      `json:"text,omitempty"`
	Reasoning          *responsesReasoningConfig `json:"reasoning,omitempty"`
	Metadata           json.RawMessage           `json:"metadata,omitempty"`
	User               string                    `json:"user,omitempty"`

	// OpenAI-specific fields tracked in drops (never copied onto canonicalReq).
	ServiceTier      json.RawMessage `json:"service_tier,omitempty"`
	PromptCacheKey   string          `json:"prompt_cache_key,omitempty"`
	SafetyIdentifier string          `json:"safety_identifier,omitempty"`
	Truncation       json.RawMessage `json:"truncation,omitempty"`
	Include          json.RawMessage `json:"include,omitempty"`
	TopLogprobs      *int            `json:"top_logprobs,omitempty"`
	MaxToolCalls     *int            `json:"max_tool_calls,omitempty"`
}

type responsesTextConfig struct {
	Format    json.RawMessage `json:"format,omitempty"`
	Verbosity string          `json:"verbosity,omitempty"`
}

type responsesReasoningConfig struct {
	Effort  string `json:"effort,omitempty"`
	Summary string `json:"summary,omitempty"`
}

type responsesInputItem struct {
	Type      string                 `json:"type,omitempty"`
	ID        string                 `json:"id,omitempty"`
	Role      string                 `json:"role,omitempty"`
	Content   json.RawMessage        `json:"content,omitempty"`
	CallID    string                 `json:"call_id,omitempty"`
	Name      string                 `json:"name,omitempty"`
	Arguments string                 `json:"arguments,omitempty"`
	Output    json.RawMessage        `json:"output,omitempty"`
	Summary   []responsesSummaryPart `json:"summary,omitempty"`
}

type responsesContentPart struct {
	Type       string          `json:"type"`
	Text       string          `json:"text,omitempty"`
	Refusal    string          `json:"refusal,omitempty"`
	ImageURL   string          `json:"image_url,omitempty"`
	Detail     string          `json:"detail,omitempty"`
	FileID     string          `json:"file_id,omitempty"`
	FileData   string          `json:"file_data,omitempty"`
	FileURL    string          `json:"file_url,omitempty"`
	Filename   string          `json:"filename,omitempty"`
	InputAudio json.RawMessage `json:"input_audio,omitempty"`
}

type responsesToolDef struct {
	Type        string          `json:"type"`
	Name        string          `json:"name,omitempty"`
	Description string          `json:"description,omitempty"`
	Parameters  json.RawMessage `json:"parameters,omitempty"`
	Strict      *bool           `json:"strict,omitempty"`
	Function    *struct {
		Name        string          `json:"name,omitempty"`
		Description string          `json:"description,omitempty"`
		Parameters  json.RawMessage `json:"parameters,omitempty"`
		Strict      *bool           `json:"strict,omitempty"`
	} `json:"function,omitempty"`
}

// ── Outbound Response Wire Types ─────────────────────────────────────────────

type responsesResponse struct {
	ID                string                      `json:"id"`
	Object            string                      `json:"object"`
	CreatedAt         int64                       `json:"created_at"`
	Model             string                      `json:"model"`
	Status            string                      `json:"status"`
	IncompleteDetails *responsesIncompleteDetails `json:"incomplete_details"`
	Error             any                         `json:"error"`
	Output            []any                       `json:"output"`
	Usage             *responsesUsage             `json:"usage,omitempty"`
	ParallelToolCalls bool                        `json:"parallel_tool_calls"`
	Tools             []any                       `json:"tools"`
	ToolChoice        string                      `json:"tool_choice"`
	Store             bool                        `json:"store"`
}

type responsesIncompleteDetails struct {
	Reason string `json:"reason"`
}

// Per-kind output item and content part wire types without omitempty on
// spec-required fields (content, summary, arguments, text, refusal, annotations)
// so empty slices and empty strings are always emitted in both streaming
// *.added/*.done events and non-streaming responses.

type responsesMessageItem struct {
	ID      string `json:"id"`
	Type    string `json:"type"`
	Status  string `json:"status"`
	Role    string `json:"role"`
	Content []any  `json:"content"`
}

type responsesOutputTextPart struct {
	Type        string          `json:"type"`
	Text        string          `json:"text"`
	Annotations json.RawMessage `json:"annotations"`
}

type responsesRefusalPart struct {
	Type    string `json:"type"`
	Refusal string `json:"refusal"`
}

type responsesFunctionCallItem struct {
	ID        string `json:"id"`
	Type      string `json:"type"`
	Status    string `json:"status"`
	CallID    string `json:"call_id"`
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

type responsesReasoningItem struct {
	ID      string                 `json:"id"`
	Type    string                 `json:"type"`
	Status  string                 `json:"status"`
	Summary []responsesSummaryPart `json:"summary"`
}

type responsesSummaryPart struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

type responsesUsage struct {
	InputTokens         int                         `json:"input_tokens"`
	InputTokensDetails  responsesInputTokensDetails `json:"input_tokens_details"`
	OutputTokens        int                         `json:"output_tokens"`
	OutputTokensDetails responsesOutputTokensDetail `json:"output_tokens_details"`
	TotalTokens         int                         `json:"total_tokens"`
}

type responsesInputTokensDetails struct {
	CachedTokens int `json:"cached_tokens"`
}

type responsesOutputTokensDetail struct {
	ReasoningTokens int `json:"reasoning_tokens"`
}
