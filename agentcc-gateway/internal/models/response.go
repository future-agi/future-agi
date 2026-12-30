package models

import (
	"encoding/json"
	"reflect"
	"slices"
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
	// UpstreamProvider is OpenRouter's `provider` field: the upstream that
	// served the request. Decoded here so every OpenAI-format adapter reads
	// it without change; it passes through to the client as OpenRouter sends it.
	UpstreamProvider string `json:"provider,omitempty"`

	// Extra carries the response fields this struct does not name, so a
	// provider's own additions reach the caller: Perplexity's citations and
	// search_results, and whatever the next provider adds. See passthrough.go.
	Extra map[string]json.RawMessage `json:"-"`

	// SchemaMissed says that the answer never matched the schema it was asked for,
	// and that the same request can succeed: it is not cached.
	SchemaMissed bool `json:"-"`

	// CallsWhole says that the provider went on after the last tool call: it is whole,
	// also when the answer ended at its limit.
	CallsWhole bool `json:"-"`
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
	Index              int              `json:"index"`
	Message            Message          `json:"message"`
	FinishReason       string           `json:"finish_reason"`
	NativeFinishReason string           `json:"native_finish_reason,omitempty"`
	Logprobs           *json.RawMessage `json:"logprobs,omitempty"`

	// MessageTexts are the texts of the messages whose text Message has as one, in
	// their order, for an answer of the Responses API that has more than one. Only
	// the checks on the answer read them: they are never logged or sent.
	MessageTexts []string `json:"-"`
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
		if c.Message.HasCalls() || c.Message.Audio != nil || c.Message.Refusal != nil {
			c.Message.Content = json.RawMessage(`null`)
		} else {
			c.Message.Content = json.RawMessage(`""`)
		}
	}
	return json.Marshal((*Alias)(&c))
}

type Usage struct {
	// Estimated is internal provenance, never a vendor or wire field.
	Estimated bool           `json:"-"`
	Media     *MediaEvidence `json:"-"`
	// Decoded presence is internal: an absent/null counter is not measured zero.
	// costContested marks a valid total that a later event explicitly
	// contested with an invalid cost (MergeUsage).
	usageDecoded       bool
	promptReported     bool
	completionReported bool
	costContested      bool
	// outputPending marks a prompt-only report sent before the output it
	// announces (MarkOutputPending).
	outputPending bool
	// Measured output components remain lower bounds when candidates are absent.
	completionFloor         int
	PromptTokens            int              `json:"prompt_tokens"`
	CompletionTokens        int              `json:"completion_tokens"`
	TotalTokens             int              `json:"total_tokens"`
	PromptTokensDetails     *json.RawMessage `json:"prompt_tokens_details,omitempty"`
	CompletionTokensDetails *json.RawMessage `json:"completion_tokens_details,omitempty"`
	// CacheCreationInputTokens is the write subset of PromptTokens. CacheCreation
	// breaks that subset down by lifetime when the upstream reports it.
	CacheCreationInputTokens int            `json:"cache_creation_input_tokens,omitempty"`
	CacheCreation            *CacheCreation `json:"cache_creation,omitempty"`
	// HalfDayWriteTokens is the part of an OpenAI prompt's cache writes kept
	// for 12 hours, which cost more than the default 30 minutes.
	HalfDayWriteTokens int `json:"-"`
	// ServiceTier is the tier that the answer named, as it named it; "" for none.
	ServiceTier string `json:"-"`
	// ServerToolUse counts provider-executed tool calls, which are billed per
	// call on top of tokens.  A response that reports tokens alone understates
	// what the request cost.
	ServerToolUse *ServerToolUsage `json:"server_tool_use,omitempty"`
	// Cost is the charge an upstream reports for the request in USD
	// (OpenRouter sends it on every response). The gateway prefers it to its
	// own price table, and rewrites it to the billed amount before a managed
	// response reaches the client.
	Cost *float64 `json:"cost,omitempty"`
	// CostDecimal preserves the original JSON number for exact monetary pricing.
	// It is never rewritten when Cost is replaced with the customer-facing total.
	CostDecimal string `json:"-"`
	// IsByok and CostDetails are OpenRouter's usage fields (plan section 6.6).
	IsByok      *bool             `json:"is_byok,omitempty"`
	CostDetails *UsageCostDetails `json:"cost_details,omitempty"`

	// PromptDetails and CompletionDetails are the parsed token details. They
	// never marshal: PromptTokensDetails and CompletionTokensDetails stay raw
	// so subfields the gateway does not know pass through unchanged.
	// ParseDetails fills them from the raw fields; MergeDetails writes them
	// back.
	PromptDetails     PromptTokensDetails     `json:"-"`
	CompletionDetails CompletionTokensDetails `json:"-"`

	// Extra carries a provider's own counters, such as Perplexity's
	// citation_tokens and num_search_queries. See passthrough.go.
	Extra map[string]json.RawMessage `json:"-"`
}

// UnmarshalJSON normalizes input/output token aliases while preserving provider extras.
func (u *Usage) UnmarshalJSON(data []byte) error {
	type Alias Usage
	var a Alias
	// A malformed monetary field is missing billing evidence, not grounds for
	// dropping the entire generation (including its identity and token counts).
	// The token counters are read in both spellings: prompt_tokens and
	// completion_tokens, or the input_tokens and output_tokens aliases.
	var decoded struct {
		*Alias
		Cost             json.RawMessage `json:"cost"`
		IsByok           json.RawMessage `json:"is_byok"`
		CostDetails      json.RawMessage `json:"cost_details"`
		PromptTokens     ReportedCount   `json:"prompt_tokens"`
		CompletionTokens ReportedCount   `json:"completion_tokens"`
		InputTokens      ReportedCount   `json:"input_tokens"`
		OutputTokens     ReportedCount   `json:"output_tokens"`
		TotalTokens      ReportedCount   `json:"total_tokens"`
	}
	decoded.Alias = &a
	if err := json.Unmarshal(data, &decoded); err != nil {
		return err
	}
	if len(decoded.Cost) > 0 {
		var cost *float64
		if json.Unmarshal(decoded.Cost, &cost) == nil {
			a.Cost = cost
		}
	}
	// is_byok and cost_details are read the same way: a value of the wrong
	// type (is_byok: "true") leaves the typed field unset, and the call is
	// not BYOK, rather than failing the usage.
	if len(decoded.IsByok) > 0 {
		var byok *bool
		if json.Unmarshal(decoded.IsByok, &byok) == nil {
			a.IsByok = byok
		}
	}
	if len(decoded.CostDetails) > 0 {
		var details *UsageCostDetails
		if json.Unmarshal(decoded.CostDetails, &details) == nil {
			a.CostDetails = details
		}
	}
	*u = Usage(a)
	// An explicit zero in the canonical spelling must win over its alias.
	prompt, completion := decoded.PromptTokens.Pointer(), decoded.CompletionTokens.Pointer()
	if prompt == nil {
		prompt = decoded.InputTokens.Pointer()
	}
	if completion == nil {
		completion = decoded.OutputTokens.Pointer()
	}
	u.TotalTokens = decoded.TotalTokens.Int()
	if prompt != nil {
		u.PromptTokens = *prompt
	}
	if completion != nil {
		u.CompletionTokens = *completion
	}
	if u.TotalTokens == 0 && prompt != nil && completion != nil {
		u.TotalTokens = u.PromptTokens + u.CompletionTokens
	}
	u.CostDecimal = string(decoded.Cost)
	u.usageDecoded = true
	u.promptReported = prompt != nil && *prompt >= 0
	u.completionReported = completion != nil && *completion >= 0
	extra, err := captureExtra(data, reflect.TypeFor[Usage](), "cache_creation_input_tokens", "cache_creation")
	if err != nil {
		return err
	}
	// The vendor's cost keys also stay in Extra exactly as sent, the way
	// every other key the struct does not model does, so a reader of the
	// usage extras (the cost plugin's reported-cost readers) sees the
	// vendor's own object, a Perplexity cost object or a non-bool is_byok
	// included. MarshalJSON writes such a copy back only where its typed
	// field is unset.
	for key, raw := range map[string]json.RawMessage{
		"cost": decoded.Cost, "is_byok": decoded.IsByok, "cost_details": decoded.CostDetails,
	} {
		if len(raw) == 0 {
			continue
		}
		if extra == nil {
			extra = make(map[string]json.RawMessage, 3)
		}
		extra[key] = raw
	}
	u.Extra = extra
	u.adoptTopLevelCachedTokens()
	return nil
}

// adoptTopLevelCachedTokens copies a top-level cached_tokens, which Moonshot
// documents, into the prompt details, where every reader looks for the count.
// A cached_tokens key in prompt_tokens_details wins.
func (u *Usage) adoptTopLevelCachedTokens() {
	var reported ReportedCount
	if json.Unmarshal(u.Extra["cached_tokens"], &reported) != nil || reported.Int() == 0 {
		return
	}
	cached := reported.Int()
	var details map[string]json.RawMessage
	if u.PromptTokensDetails != nil && json.Unmarshal(*u.PromptTokensDetails, &details) != nil {
		return
	}
	if _, stated := details["cached_tokens"]; !stated {
		u.PromptTokensDetails = mergeTokenDetails(u.PromptTokensDetails, map[string]int{"cached_tokens": cached})
	}
}

// vendorCostKeys are the usage keys the typed Cost, IsByok and CostDetails
// fields own on the wire. UnmarshalJSON also keeps the vendor's raw values in
// Extra. A typed field that is set decides what the client sees (a managed
// response's billed Cost), and its copy is never written back, so no key is
// written twice. One the typed field could not take (Perplexity's cost
// object) is passed through as the vendor sent it. WithoutVendorCost drops
// the copies with the typed fields, for a usage whose upstream charge is
// withheld.
var vendorCostKeys = [...]string{"cost", "is_byok", "cost_details"}

// typedVendorCost reports whether u's typed field for the vendor cost key
// is set.
func (u *Usage) typedVendorCost(key string) bool {
	switch key {
	case "cost":
		return u.Cost != nil
	case "is_byok":
		return u.IsByok != nil
	default:
		return u.CostDetails != nil
	}
}

// HasVendorCost reports whether u carries any part of the upstream's
// statement of its charge: a typed Cost, IsByok or CostDetails, or the
// vendor's own copy of one of those keys in Extra.
func (u *Usage) HasVendorCost() bool {
	if u.Cost != nil || u.IsByok != nil || u.CostDetails != nil {
		return true
	}
	for _, k := range vendorCostKeys {
		if _, ok := u.Extra[k]; ok {
			return true
		}
	}
	return false
}

// WithoutVendorCost clears the upstream's statement of its charge from u, a
// copy, as the client sees it: the typed Cost, IsByok and CostDetails and the
// vendor's own copies of those keys in Extra. Extra is replaced, never
// modified, as a copy of u shares it.
func (u *Usage) WithoutVendorCost() {
	u.Cost, u.IsByok, u.CostDetails = nil, nil, nil
	u.Extra = withoutKeys(u.Extra, func(k string) bool { return slices.Contains(vendorCostKeys[:], k) })
}

// withoutKeys is extra without the keys drop names: extra itself when it
// has none of them, else a copy.
func withoutKeys(extra map[string]json.RawMessage, drop func(string) bool) map[string]json.RawMessage {
	for key := range extra {
		if !drop(key) {
			continue
		}
		out := make(map[string]json.RawMessage, len(extra))
		for k, v := range extra {
			if !drop(k) {
				out[k] = v
			}
		}
		return out
	}
	return extra
}

func (u Usage) MarshalJSON() ([]byte, error) {
	type Alias Usage
	data, err := json.Marshal((*Alias)(&u))
	if err != nil {
		return nil, err
	}
	extra := withoutKeys(u.Extra, func(k string) bool {
		return slices.Contains(vendorCostKeys[:], k) && u.typedVendorCost(k)
	})
	return mergeExtra(mediaUsageJSON(u, data), extra)
}

// UsageCostDetails is OpenRouter's usage.cost_details, in USD.
type UsageCostDetails struct {
	UpstreamInferenceCost            *float64 `json:"upstream_inference_cost,omitempty"`
	UpstreamInferencePromptCost      *float64 `json:"upstream_inference_prompt_cost,omitempty"`
	UpstreamInferenceCompletionsCost *float64 `json:"upstream_inference_completions_cost,omitempty"`
}

// PromptTokensDetails is the part of usage.prompt_tokens_details the gateway
// reads.
type PromptTokensDetails struct {
	CachedTokens     int `json:"cached_tokens,omitempty"`
	CacheWriteTokens int `json:"cache_write_tokens,omitempty"`
	AudioTokens      int `json:"audio_tokens,omitempty"`
}

func (d *PromptTokensDetails) UnmarshalJSON(data []byte) error {
	var counts struct {
		Cached ReportedCount `json:"cached_tokens"`
		Writes ReportedCount `json:"cache_write_tokens"`
		Audio  ReportedCount `json:"audio_tokens"`
	}
	err := json.Unmarshal(data, &counts)
	d.CachedTokens, d.CacheWriteTokens, d.AudioTokens = counts.Cached.Int(), counts.Writes.Int(), counts.Audio.Int()
	return err
}

// CompletionTokensDetails is the part of usage.completion_tokens_details the
// gateway reads.
type CompletionTokensDetails struct {
	ReasoningTokens int `json:"reasoning_tokens,omitempty"`
	AudioTokens     int `json:"audio_tokens,omitempty"`
	ImageTokens     int `json:"image_tokens,omitempty"`
}

func (d *CompletionTokensDetails) UnmarshalJSON(data []byte) error {
	var counts struct {
		Reasoning ReportedCount `json:"reasoning_tokens"`
		Audio     ReportedCount `json:"audio_tokens"`
		Image     ReportedCount `json:"image_tokens"`
	}
	err := json.Unmarshal(data, &counts)
	d.ReasoningTokens, d.AudioTokens, d.ImageTokens = counts.Reasoning.Int(), counts.Audio.Int(), counts.Image.Int()
	return err
}

// ServerToolUsage mirrors Anthropic's usage.server_tool_use block, and
// carries the other providers' provider-run tool counts in the same place
// (plan V2), each filled by the provider's own translation and priced by
// the cost plugin from the server-tool fee table.
type ServerToolUsage struct {
	// WebSearchRequests counts searches: Anthropic's web_search_requests,
	// and OpenAI's web_search_call items made with the web_search tool.
	WebSearchRequests int `json:"web_search_requests,omitempty"`
	// WebFetchRequests is Anthropic's web_fetch_requests (tokens only).
	WebFetchRequests int `json:"web_fetch_requests,omitempty"`
	// CodeExecutionRequests is Anthropic's code-execution count.
	CodeExecutionRequests int `json:"code_execution_requests,omitempty"`
	// WebSearchPreviewRequests counts OpenAI web_search_call items made
	// with the web_search_preview tool, which is priced apart.
	WebSearchPreviewRequests int `json:"web_search_preview_requests,omitempty"`
	// FileSearchRequests counts OpenAI file_search_call items.
	FileSearchRequests int `json:"file_search_requests,omitempty"`
	// WebSearchQueries is Gemini's groundingMetadata.webSearchQueries,
	// summed over the candidates (Gemini 3 and later bill per query).
	WebSearchQueries int `json:"web_search_queries,omitempty"`
	// GroundedPrompts is 1 when a Gemini candidate was grounded with
	// Google Search (Gemini 2.5 bills per grounded prompt);
	// MapsGroundedPrompts likewise for Google Maps.
	GroundedPrompts     int `json:"grounded_prompts,omitempty"`
	MapsGroundedPrompts int `json:"maps_grounded_prompts,omitempty"`
	// Containers are the code-execution containers the response used, one
	// entry per container.
	Containers []ServerToolContainer `json:"containers,omitempty"`
}

// ServerToolContainer is one provider-run container a response used.
type ServerToolContainer struct {
	ID string `json:"id,omitempty"`
	// MemoryGB is an OpenAI container's size; 0 when the provider has one
	// size (Anthropic) or the size is unknown.
	MemoryGB int `json:"memory_gb,omitempty"`
	// Minutes is how long the container ran, 0 when the provider does not
	// report it (the fee is then the minimum, an estimate).
	Minutes int `json:"minutes,omitempty"`
}

// StreamChunk represents a single SSE chunk in a streaming response.
type StreamChunk struct {
	// GenerationConflict carries prefix identity disagreement through buffering.
	GenerationConflict bool                   `json:"-"`
	ID                 string                 `json:"id"`
	Object             string                 `json:"object"`
	Created            int64                  `json:"created"`
	Model              string                 `json:"model"`
	Choices            []StreamChoice         `json:"choices"`
	Usage              *Usage                 `json:"usage,omitempty"`
	AgentccMetadata    *AgentccStreamMetadata `json:"agentcc_metadata,omitempty"`
	SystemFingerprint  string                 `json:"system_fingerprint,omitempty"`
	// UpstreamProvider is OpenRouter's `provider` field on a stream chunk.
	UpstreamProvider string `json:"provider,omitempty"`

	// Extra carries the chunk fields this struct does not name. A provider
	// that sends its citations on the last chunk rather than in a whole
	// response needs this to reach a streaming caller. See passthrough.go.
	Extra map[string]json.RawMessage `json:"-"`

	// ProvisionalUsage carries reported prompt counts for accounting if the
	// stream ends before final usage. It is not a client-visible usage chunk.
	ProvisionalUsage *Usage `json:"-"`

	// ServiceTier is the tier of an answer whose own format is not this one. In a chat
	// chunk it is in Extra (AnsweredTier).
	ServiceTier string `json:"-"`

	// Acknowledgement marks a chunk sent on the upstream's acknowledgement.
	Acknowledgement bool `json:"-"`

	// ReceivedAt is when the provider read this chunk from upstream.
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

// AgentccStreamMetadata is the gateway's evidence object at the end of a
// stream (plan section 6.6). Cost and LatencyMs are the v1 fields; every
// other field is omitted when empty.
type AgentccStreamMetadata struct {
	Cost      float64 `json:"cost"`
	LatencyMs int64   `json:"latency_ms"`

	RequestID          string                      `json:"request_id,omitempty"`
	GenerationID       string                      `json:"generation_id,omitempty"`
	ModelUsed          string                      `json:"model_used,omitempty"`
	Provider           string                      `json:"provider,omitempty"`
	BillingMode        string                      `json:"billing_mode,omitempty"`
	CostUpstream       *float64                    `json:"cost_upstream,omitempty"`
	CostSource         string                      `json:"cost_source,omitempty"`
	CreditsRemaining   *float64                    `json:"credits_remaining,omitempty"`
	BudgetRemainingUSD *float64                    `json:"budget_remaining_usd,omitempty"`
	Attempts           int                         `json:"attempts,omitempty"`
	PolicyVersion      string                      `json:"policy_version,omitempty"`
	PolicyVariant      string                      `json:"policy_variant,omitempty"`
	Auto               *AgentccStreamAuto          `json:"auto,omitempty"`
	UpstreamProvider   string                      `json:"upstream_provider,omitempty"`
	ContentMode        string                      `json:"content_mode,omitempty"`
	Guardrail          *AgentccStreamGuardrailInfo `json:"guardrail,omitempty"`
}

// AgentccStreamAuto is the auto-routing part of the stream evidence object.
type AgentccStreamAuto struct {
	Model    string `json:"model,omitempty"`
	Tier     string `json:"tier,omitempty"`
	Reason   string `json:"reason,omitempty"`
	Step     string `json:"step,omitempty"`
	Affinity string `json:"affinity,omitempty"`
}

// AgentccStreamGuardrailInfo is the guardrail part of the stream evidence
// object.
type AgentccStreamGuardrailInfo struct {
	ToolCallsBlocked []string `json:"tool_calls_blocked,omitempty"`
}

type StreamChoice struct {
	Index              int     `json:"index"`
	Delta              Delta   `json:"delta"`
	FinishReason       *string `json:"finish_reason"`
	NativeFinishReason *string `json:"native_finish_reason,omitempty"`
}

type Delta struct {
	// Images also appears in image-only SSE deltas, with no text content.
	Images           json.RawMessage `json:"images,omitempty"`
	Role             string          `json:"role,omitempty"`
	Content          *string         `json:"content,omitempty"`
	Audio            *MessageAudio   `json:"audio,omitempty"`
	Refusal          *string         `json:"refusal,omitempty"`
	ReasoningContent *string         `json:"reasoning_content,omitempty"`
	// Preserve OpenRouter continuation state, including late signature deltas.
	Reasoning        *string         `json:"reasoning,omitempty"`
	ReasoningDetails json.RawMessage `json:"reasoning_details,omitempty"`
	ToolCalls        []ToolCallDelta `json:"tool_calls,omitempty"`
	// FunctionCall is a part of the legacy form of one call.
	FunctionCall *FunctionCallDelta `json:"function_call,omitempty"`
}

type ToolCallDelta struct {
	Index    int                `json:"index"`
	ID       string             `json:"id,omitempty"`
	Type     string             `json:"type,omitempty"`
	Function *FunctionCallDelta `json:"function,omitempty"`
	// Custom says that Function is a part of a custom tool's call: of its name and
	// its input (ToolTypeCustom). Only the first part of a call names its type.
	Custom bool `json:"-"`
	// A signature-only delta need not repeat the tool ID or function.
	ExtraContent json.RawMessage `json:"extra_content,omitempty"`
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
type GenerationPricingAPI struct {
	Unit     string `json:"unit"`
	Currency string `json:"currency"`
	Amount   string `json:"amount"`
}

type EnrichedModelObject struct {
	GenerationPricing *GenerationPricingAPI `json:"generation_pricing,omitempty"`
	ID                string                `json:"id"`
	Object            string                `json:"object"`
	Created           int64                 `json:"created"`
	OwnedBy           string                `json:"owned_by"`
	MaxInputTokens    int                   `json:"max_input_tokens,omitempty"`
	MaxOutputTokens   int                   `json:"max_output_tokens,omitempty"`
	Pricing           *ModelPricingAPI      `json:"pricing,omitempty"`
	Capabilities      *ModelCapsAPI         `json:"capabilities,omitempty"`
	Mode              string                `json:"mode,omitempty"`
	Deprecated        bool                  `json:"deprecated,omitempty"`
	FallbackProviders []string              `json:"fallback_providers,omitempty"`
	// BillingMode identifies the billing path for this model (for example, "byos").
	BillingMode string `json:"billing_mode,omitempty"`
	// AccountPool marks models supplied by a connected account pool.
	AccountPool bool `json:"account_pool,omitempty"`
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

// ParseDetails fills PromptDetails and CompletionDetails from the raw token
// details. A raw field that is absent or not a JSON object leaves its sidecar
// as it is.
func (u *Usage) ParseDetails() {
	if u.PromptTokensDetails != nil {
		var d PromptTokensDetails
		if json.Unmarshal(*u.PromptTokensDetails, &d) == nil {
			u.PromptDetails = d
		}
	}
	if u.CompletionTokensDetails != nil {
		var d CompletionTokensDetails
		if json.Unmarshal(*u.CompletionTokensDetails, &d) == nil {
			u.CompletionDetails = d
		}
	}
}

// MergeDetails writes the sidecar values back into the raw token details,
// keeping every subfield it does not know. A raw field is rewritten only when
// a non-zero sidecar value differs from it, so details that did not change
// stay byte-for-byte as the upstream sent them. A zero sidecar value never
// clears a raw one. A raw field that is not a JSON object is left alone.
func (u *Usage) MergeDetails() {
	u.PromptTokensDetails = mergeTokenDetails(u.PromptTokensDetails, map[string]int{
		"cached_tokens":      u.PromptDetails.CachedTokens,
		"cache_write_tokens": u.PromptDetails.CacheWriteTokens,
		"audio_tokens":       u.PromptDetails.AudioTokens,
	})
	u.CompletionTokensDetails = mergeTokenDetails(u.CompletionTokensDetails, map[string]int{
		"reasoning_tokens": u.CompletionDetails.ReasoningTokens,
	})
}

// mergeTokenDetails returns raw with each non-zero value in set written over
// it, or raw itself when nothing changes.
func mergeTokenDetails(raw *json.RawMessage, set map[string]int) *json.RawMessage {
	var fields map[string]json.RawMessage
	if raw != nil {
		if err := json.Unmarshal(*raw, &fields); err != nil || fields == nil {
			return raw
		}
	}
	changed := false
	for key, v := range set {
		if v == 0 {
			continue
		}
		if cur, ok := fields[key]; ok {
			var n int
			if json.Unmarshal(cur, &n) == nil && n == v {
				continue
			}
		}
		if fields == nil {
			fields = make(map[string]json.RawMessage, len(set))
		}
		fields[key] = json.RawMessage(strconv.Itoa(v))
		changed = true
	}
	if !changed {
		return raw
	}
	b, err := json.Marshal(fields)
	if err != nil {
		return raw
	}
	out := json.RawMessage(b)
	return &out
}

// CacheCreation breaks down cache creation tokens by lifetime when reported.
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

// CachedTokens is prompt_tokens_details.cached_tokens: the part of
// PromptTokens read from the provider's prompt cache, or 0 if not reported.
func (u *Usage) CachedTokens() int {
	if u == nil {
		return 0
	}
	raw := u.Extra["input_tokens_details"]
	if u.PromptTokensDetails != nil {
		raw = *u.PromptTokensDetails
	}
	if len(raw) == 0 {
		return 0
	}
	var details struct {
		CachedTokens ReportedCount `json:"cached_tokens"`
	}
	if json.Unmarshal(raw, &details) != nil {
		return 0
	}
	return details.CachedTokens.Int()
}

// CacheWriteTokens is prompt_tokens_details.cache_write_tokens: the part of PromptTokens
// written to the provider's prompt cache, or 0 if not reported.
func (u *Usage) CacheWriteTokens() int {
	if u == nil {
		return 0
	}
	if u.PromptDetails.CacheWriteTokens > 0 || u.PromptTokensDetails == nil {
		return u.PromptDetails.CacheWriteTokens
	}
	var details PromptTokensDetails
	if json.Unmarshal(*u.PromptTokensDetails, &details) != nil {
		return 0
	}
	return details.CacheWriteTokens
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
