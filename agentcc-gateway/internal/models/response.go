package models

import (
	"encoding/json"
	"reflect"
	"strconv"
	"time"
)

// ChatCompletionResponse represents an OpenAI-compatible chat completion response.
type ChatCompletionResponse struct {
	ID                string   `json:"id"`
	Object            string   `json:"object"`
	Created           int64    `json:"created"`
	Model             string   `json:"model"`
	Choices           []Choice `json:"choices"`
	Usage             *Usage   `json:"usage,omitempty"`
	SystemFingerprint string   `json:"system_fingerprint,omitempty"`
	ServiceTier       string   `json:"service_tier,omitempty"`

	// Extra carries the response fields this struct does not name, so a
	// provider's own additions reach the caller: Perplexity's citations and
	// search_results, and whatever the next provider adds. See passthrough.go.
	Extra map[string]json.RawMessage `json:"-"`
}

func (r *ChatCompletionResponse) UnmarshalJSON(data []byte) error {
	type Alias ChatCompletionResponse
	var a Alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*r = ChatCompletionResponse(a)
	extra, err := captureExtra(data, reflect.TypeFor[ChatCompletionResponse]())
	if err != nil {
		return err
	}
	r.Extra = extra
	return nil
}

func (r ChatCompletionResponse) MarshalJSON() ([]byte, error) {
	type Alias ChatCompletionResponse
	data, err := json.Marshal((*Alias)(&r))
	if err != nil {
		return nil, err
	}
	return mergeExtra(data, r.Extra)
}

type Choice struct {
	Index        int              `json:"index"`
	Message      Message          `json:"message"`
	FinishReason string           `json:"finish_reason"`
	Logprobs     *json.RawMessage `json:"logprobs,omitempty"`
}

// MarshalJSON guarantees the assistant message always carries a "content" key.
//
// Message.Content is omitempty (it has to be: the same struct is marshaled back
// out on the request path, where a null content is rejected upstream), so a
// message with no text drops the key entirely. Providers that translate a
// non-OpenAI response leave Content unset whenever the model returned no text —
// a tool-call-only reply, or one where reasoning consumed the whole budget — and
// clients that expect the OpenAI shape then read a message with no content field
// at all. Normalizing here rather than in each provider keeps the guarantee in
// one place; Choice is only ever marshaled on the response path.
//
// The value mirrors OpenAI: null when the model called tools, empty string
// otherwise.
func (c Choice) MarshalJSON() ([]byte, error) {
	type Alias Choice
	if c.Message.Content == nil {
		if len(c.Message.ToolCalls) > 0 {
			c.Message.Content = json.RawMessage(`null`)
		} else {
			c.Message.Content = json.RawMessage(`""`)
		}
	}
	return json.Marshal((*Alias)(&c))
}

type Usage struct {
	PromptTokens            int              `json:"prompt_tokens"`
	CompletionTokens        int              `json:"completion_tokens"`
	TotalTokens             int              `json:"total_tokens"`
	PromptTokensDetails     *json.RawMessage `json:"prompt_tokens_details,omitempty"`
	CompletionTokensDetails *json.RawMessage `json:"completion_tokens_details,omitempty"`
	// CacheCreationInputTokens is the write subset of PromptTokens. CacheCreation
	// breaks that subset down by lifetime when the upstream reports it.
	CacheCreationInputTokens int            `json:"cache_creation_input_tokens,omitempty"`
	CacheCreation            *CacheCreation `json:"cache_creation,omitempty"`
	// ServerToolUse counts provider-executed tool calls, which are billed per
	// call on top of tokens.  A response that reports tokens alone understates
	// what the request cost.
	ServerToolUse *ServerToolUsage `json:"server_tool_use,omitempty"`

	// Extra carries a provider's own counters, such as Perplexity's
	// citation_tokens and num_search_queries. See passthrough.go.
	Extra map[string]json.RawMessage `json:"-"`
}

type CacheCreation struct {
	FiveMinuteTokens int `json:"ephemeral_5m_input_tokens,omitempty"`
	OneHourTokens    int `json:"ephemeral_1h_input_tokens,omitempty"`

	extra map[string]json.RawMessage
}

func (c *CacheCreation) UnmarshalJSON(data []byte) error {
	type alias CacheCreation
	var a alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	var err error
	a.extra, err = captureExtra(data, reflect.TypeFor[CacheCreation](), "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
	if err != nil {
		return err
	}
	*c = CacheCreation(a)
	return nil
}

func (c CacheCreation) MarshalJSON() ([]byte, error) {
	type alias CacheCreation
	data, err := json.Marshal(alias(c))
	if err != nil {
		return nil, err
	}
	return mergeExtra(data, c.extra)
}

// UnmarshalJSON normalizes input/output token aliases while preserving provider extras.
func (u *Usage) UnmarshalJSON(data []byte) error {
	type Alias Usage
	var a struct {
		Alias
		PromptTokens     *int `json:"prompt_tokens"`
		CompletionTokens *int `json:"completion_tokens"`
		InputTokens      *int `json:"input_tokens"`
		OutputTokens     *int `json:"output_tokens"`
	}
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*u = Usage(a.Alias)
	// An explicit zero in the canonical spelling must win over its alias.
	if a.PromptTokens != nil {
		u.PromptTokens = *a.PromptTokens
	} else if a.InputTokens != nil {
		u.PromptTokens = *a.InputTokens
	}
	if a.CompletionTokens != nil {
		u.CompletionTokens = *a.CompletionTokens
	} else if a.OutputTokens != nil {
		u.CompletionTokens = *a.OutputTokens
	}
	if u.TotalTokens == 0 {
		u.TotalTokens = u.PromptTokens + u.CompletionTokens
	}
	extra, err := captureExtra(data, reflect.TypeFor[Usage](), "cache_creation_input_tokens", "cache_creation")
	if err != nil {
		return err
	}
	u.Extra = extra
	return nil
}

func (u Usage) MarshalJSON() ([]byte, error) {
	type Alias Usage
	data, err := json.Marshal((*Alias)(&u))
	if err != nil {
		return nil, err
	}
	return mergeExtra(data, u.Extra)
}

// CachedTokens is prompt_tokens_details.cached_tokens: the part of
// PromptTokens read from the provider's prompt cache, or 0 if not reported.
func (u *Usage) CachedTokens() int {
	if u == nil {
		return 0
	}
	raw := u.Extra["input_tokens_details"] // Responses API spelling
	if u.PromptTokensDetails != nil {
		raw = *u.PromptTokensDetails
	}
	if len(raw) == 0 {
		return 0
	}
	var details struct {
		CachedTokens int `json:"cached_tokens"`
	}
	if json.Unmarshal(raw, &details) != nil {
		return 0
	}
	return details.CachedTokens
}

// CachedTokensDetails is a prompt_tokens_details block stating cached tokens,
// or nil when there are none.
func CachedTokensDetails(cachedTokens int) *json.RawMessage {
	if cachedTokens <= 0 {
		return nil
	}
	raw := json.RawMessage(`{"cached_tokens":` + strconv.Itoa(cachedTokens) + `}`)
	return &raw
}

// ServerToolUsage mirrors Anthropic's usage.server_tool_use block.
type ServerToolUsage struct {
	WebSearchRequests int `json:"web_search_requests,omitempty"`
}

// StreamChunk represents a single SSE chunk in a streaming response.
type StreamChunk struct {
	ID                string                 `json:"id"`
	Object            string                 `json:"object"`
	Created           int64                  `json:"created"`
	Model             string                 `json:"model"`
	Choices           []StreamChoice         `json:"choices"`
	Usage             *Usage                 `json:"usage,omitempty"`
	AgentccMetadata   *AgentccStreamMetadata `json:"agentcc_metadata,omitempty"`
	SystemFingerprint string                 `json:"system_fingerprint,omitempty"`

	// Extra carries the chunk fields this struct does not name. A provider
	// that sends its citations on the last chunk rather than in a whole
	// response needs this to reach a streaming caller. See passthrough.go.
	Extra map[string]json.RawMessage `json:"-"`

	// ProvisionalUsage carries reported prompt counts for accounting if the
	// stream ends before final usage. It is not a client-visible usage chunk.
	ProvisionalUsage *Usage `json:"-"`

	// Acknowledgement marks a chunk sent on the upstream's acknowledgement,
	// before any output: the Responses route's response.created. It is sent
	// at once, but the routing latency is measured to the next chunk.
	Acknowledgement bool `json:"-"`
	// ReceivedAt is when the provider read this chunk from upstream, if it
	// records it, so latency is not stretched by a slow client downstream.
	ReceivedAt time.Time `json:"-"`
}

func (c *StreamChunk) UnmarshalJSON(data []byte) error {
	type Alias StreamChunk
	var a Alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*c = StreamChunk(a)
	extra, err := captureExtra(data, reflect.TypeFor[StreamChunk]())
	if err != nil {
		return err
	}
	c.Extra = extra
	return nil
}

func (c StreamChunk) MarshalJSON() ([]byte, error) {
	type Alias StreamChunk
	data, err := json.Marshal((*Alias)(&c))
	if err != nil {
		return nil, err
	}
	return mergeExtra(data, c.Extra)
}

type AgentccStreamMetadata struct {
	Cost      float64 `json:"cost"`
	LatencyMs int64   `json:"latency_ms"`
}

type StreamChoice struct {
	Index        int     `json:"index"`
	Delta        Delta   `json:"delta"`
	FinishReason *string `json:"finish_reason"`
}

type Delta struct {
	Role             string          `json:"role,omitempty"`
	Content          *string         `json:"content,omitempty"`
	ReasoningContent *string         `json:"reasoning_content,omitempty"`
	ToolCalls        []ToolCallDelta `json:"tool_calls,omitempty"`
}

type ToolCallDelta struct {
	Index    int                `json:"index"`
	ID       string             `json:"id,omitempty"`
	Type     string             `json:"type,omitempty"`
	Function *FunctionCallDelta `json:"function,omitempty"`
}

// FunctionCallDelta is the function part of one streamed tool-call delta.
//
// It is not FunctionCall: a complete call always has a name, but a stream
// sends the name once, on the first delta of a call, and every later delta
// carries only an arguments fragment. Name is omitempty so that an
// arguments-only delta goes out without a "name" key, as OpenAI sends it.
// Writing "name":"" instead tells a client that accumulates the call that its
// name is now empty, and the call is lost.
//
// Arguments is not omitempty: the first delta of a call carries
// "arguments":"" in the OpenAI shape, and clients append it either way.
type FunctionCallDelta struct {
	Name      string `json:"name,omitempty"`
	Arguments string `json:"arguments"`
}

// ModelObject represents a model in the /v1/models response.
type ModelObject struct {
	ID      string `json:"id"`
	Object  string `json:"object"`
	Created int64  `json:"created"`
	OwnedBy string `json:"owned_by"`
}

// ModelListResponse is the response for GET /v1/models.
type ModelListResponse struct {
	Object string        `json:"object"`
	Data   []ModelObject `json:"data"`
}

// EnrichedModelObject adds pricing, capabilities, and limits to the base model object.
type EnrichedModelObject struct {
	ID              string           `json:"id"`
	Object          string           `json:"object"`
	Created         int64            `json:"created"`
	OwnedBy         string           `json:"owned_by"`
	MaxInputTokens  int              `json:"max_input_tokens,omitempty"`
	MaxOutputTokens int              `json:"max_output_tokens,omitempty"`
	Pricing         *ModelPricingAPI `json:"pricing,omitempty"`
	Capabilities    *ModelCapsAPI    `json:"capabilities,omitempty"`
	Mode            string           `json:"mode,omitempty"`
	Deprecated      bool             `json:"deprecated,omitempty"`
}

// ModelPricingAPI is the API representation of model pricing (per million tokens).
type ModelPricingAPI struct {
	InputPerMTokens       float64  `json:"input_per_m_tokens"`
	OutputPerMTokens      float64  `json:"output_per_m_tokens"`
	CachedInputPerMTokens *float64 `json:"cached_input_per_m_tokens,omitempty"`
}

// ModelCapsAPI is the API representation of model capabilities.
type ModelCapsAPI struct {
	Vision          bool `json:"vision"`
	FunctionCalling bool `json:"function_calling"`
	Streaming       bool `json:"streaming"`
	ResponseSchema  bool `json:"response_schema"`
	PromptCaching   bool `json:"prompt_caching"`
	Reasoning       bool `json:"reasoning"`
}

// EnrichedModelListResponse is the enriched response for GET /v1/models.
type EnrichedModelListResponse struct {
	Object string                `json:"object"`
	Data   []EnrichedModelObject `json:"data"`
}
