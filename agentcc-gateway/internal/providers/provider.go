package providers

import (
	"context"
	"io"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
)

// Provider is the interface for calling LLM providers.
type Provider interface {
	// ID returns the provider's unique identifier.
	ID() string

	// ChatCompletion sends a non-streaming chat completion request.
	ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)

	// StreamChatCompletion sends a streaming chat completion request.
	// Returns a channel that emits chunks. The channel is closed when streaming is done.
	StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)

	// ListModels returns available models for this provider.
	ListModels(ctx context.Context) ([]models.ModelObject, error)

	// Close releases resources held by this provider.
	Close() error
}

// ClientTimeoutReporter is implemented by providers that state the client
// timeout they enforce. That timeout bounds the whole exchange, the streamed
// body included, so it caps the request's own deadline: the gateway reports
// whichever of the two is shorter as x-agentcc-timeout-ms.
type ClientTimeoutReporter interface {
	ClientTimeout() time.Duration
}

// SlotHolder is implemented by the adapters that bound their upstream calls
// (every HTTP adapter): Admission is the instance's slots, max_concurrent of
// them with its queue wait.
type SlotHolder interface {
	Admission() *admission.Limiter
}

// UpstreamModelNamer is implemented by adapters that do not send a request's
// model to their host as they get it: they drop a leading "<prefix>/" segment
// (the Anthropic, Bedrock, Gemini, Cohere and Azure adapters). UpstreamModelName
// is the id the adapter sends for model, through the same function its calls
// use. An adapter without it (the OpenAI adapter) sends the model as it is.
type UpstreamModelNamer interface {
	UpstreamModelName(model string) string
}

// PriceTableNamer is implemented by providers whose models the price table
// keys under a name the provider's ID need not match: the table lists new
// Gemini models only as "vertex_ai/gemini-4-argon" and "gemini/gemini-4-argon",
// so a Gemini provider named "vertex_ai_global" states "vertex_ai".
type PriceTableNamer interface {
	PriceTableName() string
}

// PriceTableName returns the name the price table keys p's models under, or
// "" when p states none.
func PriceTableName(p Provider) string {
	if n, ok := p.(PriceTableNamer); ok {
		return n.PriceTableName()
	}
	return ""
}

// ThoughtSignatureFallbackProvider is implemented by native Gemini/Vertex
// adapters that synthesize Google's documented skip_thought_signature_validator
// sentinel when an earlier assistant tool call carries no thought signature.
type ThoughtSignatureFallbackProvider interface {
	SupportsThoughtSignatureFallback() bool
}

// SupportsThoughtSignatureFallback reports whether p synthesizes a fallback
// thought signature sentinel on unsigned earlier assistant tool calls.
func SupportsThoughtSignatureFallback(p Provider) bool {
	f, ok := p.(ThoughtSignatureFallbackProvider)
	return ok && f.SupportsThoughtSignatureFallback()
}

// ReportedCostSource is implemented by providers whose responses may state
// what the request cost: the OpenAI-format provider. It says what the
// provider was configured as and where it sends requests, which is what
// decides whether that stated cost is trusted (see ReportedCostVendor).
type ReportedCostSource interface {
	ConfiguredType() string
	BaseURLHost() string
	IgnoresProviderCost() bool
}

// reportedCostVendors are the provider types whose responses state the
// request's cost in a unit the cost plugin reads. Each has a reader in the
// cost plugin (reported.go) and a preset whose base_url names its official
// host (config.KnownProviders).
var reportedCostVendors = []string{"openrouter", "perplexity", "xai"}

// ReportedCostVendors lists the provider types whose stated cost can be
// trusted, for the cost plugin to check it reads each one.
func ReportedCostVendors() []string { return slices.Clone(reportedCostVendors) }

// ReportedCostVendor is the vendor whose own statement of what a request
// cost the cost plugin may record for a request p served, or "" when it may
// not. p is registered under providerID: the config.yaml key, or for an org
// instance the dashboard's provider name.
//
// The vendor is p's configured type, or when its config records none (a
// dashboard provider, or an untyped config.yaml entry) providerID. It is
// trusted only when it is one of reportedCostVendors, p sends its requests to
// that vendor's official host (the hostname of its preset base_url; scheme
// and port are not compared), and its config does not set
// ignore_provider_cost. An OpenAI-compatible provider of any other type or
// name, or one that points the vendor's type at a proxy, is priced from the
// catalogue: a base URL alone never earns trust, and nor does a type alone.
func ReportedCostVendor(p Provider, providerID string) string {
	s, ok := p.(ReportedCostSource)
	if !ok || s.IgnoresProviderCost() {
		return ""
	}
	vendor := s.ConfiguredType()
	if vendor == "" {
		vendor = providerID
	}
	if !slices.Contains(reportedCostVendors, vendor) {
		return ""
	}
	official := officialHost(vendor)
	if official == "" || !strings.EqualFold(s.BaseURLHost(), official) {
		return ""
	}
	return vendor
}

// Vendor is the vendor whose own API p calls: the preset with the host of p's
// base URL, else the type its config records. It is "" when neither says, and for
// the type "openai", which is also that of any server with OpenAI's API.
func Vendor(p Provider) string {
	s, ok := p.(ReportedCostSource)
	if !ok {
		return ""
	}
	if vendor := vendorsByHost()[strings.ToLower(s.BaseURLHost())]; vendor != "" {
		return vendor
	}
	if kind := s.ConfiguredType(); kind != "openai" {
		return kind
	}
	return ""
}

var vendorsByHost = sync.OnceValue(func() map[string]string {
	hosts := make(map[string]string, len(config.KnownProviders))
	for vendor := range config.KnownProviders {
		if host := officialHost(vendor); host != "" {
			hosts[host] = vendor
		}
	}
	// Together's older address serves the same API, and saved providers have it.
	hosts["api.together.xyz"] = "together"
	return hosts
})

// OutputLimitVendor is the maker whose own API p sends its requests to ("openai",
// "anthropic" or "google"), which ends an answer at the request's output limit and
// refuses a prompt above the model's context. "" is any other address: a server
// there can do as it likes.
func OutputLimitVendor(p Provider) string {
	if k, ok := p.(interface{ OutputLimitVendor() string }); ok {
		return k.OutputLimitVendor()
	}
	return ""
}

// AcceptsStatedCost reports whether the cost plugin may record the usage.cost
// p states when nothing else prices the request. It is true for an
// OpenAI-format provider whose config does not set ignore_provider_cost,
// other than a trusted vendor, whose statement ReportedCostVendor's own
// reader has already judged. A provider that cannot say whether it sets
// ignore_provider_cost is refused.
func AcceptsStatedCost(p Provider, providerID string) bool {
	s, ok := p.(ReportedCostSource)
	return ok && !s.IgnoresProviderCost() && ReportedCostVendor(p, providerID) == ""
}

// officialHost is the hostname of vendor's preset base_url, or "".
func officialHost(vendor string) string {
	preset, ok := config.KnownProviders[vendor]
	if !ok {
		return ""
	}
	u, err := url.Parse(preset.BaseURL)
	if err != nil {
		return ""
	}
	return strings.ToLower(u.Hostname())
}

// EmbeddingProvider is implemented by providers that support embedding generation.
type EmbeddingProvider interface {
	CreateEmbedding(ctx context.Context, req *models.EmbeddingRequest) (*models.EmbeddingResponse, error)
}

// EmbeddingModelNamer is implemented by embedding adapters that send upstream
// a model name other than the one in the request they are given.
type EmbeddingModelNamer interface {
	EmbeddingModelName(model string) string
}

// EmbeddingModelName is the exact model p sends upstream for an embedding
// request for model: model itself unless p states otherwise.
func EmbeddingModelName(p any, model string) string {
	if n, ok := p.(EmbeddingModelNamer); ok {
		return n.EmbeddingModelName(model)
	}
	return model
}

// ImageProvider is implemented by providers that support image generation.
type ImageProvider interface {
	CreateImage(ctx context.Context, req *models.ImageRequest) (*models.ImageResponse, error)
}

// SpeechProvider is implemented by providers that support text-to-speech.
type SpeechProvider interface {
	// CreateSpeech returns an audio stream, its content-type, and any error.
	//
	// IMPORTANT: The caller MUST call Close() on the returned io.ReadCloser when done.
	// Some providers (e.g., Azure) hold a concurrency semaphore that is only released
	// when the ReadCloser is closed. Failing to close it will leak the semaphore and
	// eventually block all requests to the provider.
	CreateSpeech(ctx context.Context, req *models.SpeechRequest) (io.ReadCloser, string, error)
}

// TranscriptionProvider is implemented by providers that support speech-to-text.
type TranscriptionProvider interface {
	CreateTranscription(ctx context.Context, req *models.TranscriptionRequest) (*models.TranscriptionResponse, error)
}

// ResponsesProvider is implemented by providers that support the OpenAI Responses API.
type ResponsesProvider interface {
	// CreateResponse sends a Responses API request.
	// Returns the raw JSON response body for pass-through.
	CreateResponse(ctx context.Context, reqBody []byte) ([]byte, int, error)

	// StreamResponse sends a streaming Responses API request.
	// Returns a reader for the SSE stream and the response status.
	StreamResponse(ctx context.Context, reqBody []byte) (io.ReadCloser, int, error)
}

// ResponsesRetriever is an optional capability for polling a response on the
// exact provider instance that created it, not a newly resolved model route.
type ResponsesRetriever interface {
	GetResponse(ctx context.Context, responseID string) ([]byte, int, error)
}

// ChatViaResponsesProvider is implemented by providers that can carry a chat
// request over the Responses API, for a model that refuses it on chat
// completions. openai.Provider's own ChatCompletion and StreamChatCompletion
// already take that route; callers that check this interface first get the
// same answer.
type ChatViaResponsesProvider interface {
	// ChatNeedsResponses reports whether req must go to the Responses API.
	ChatNeedsResponses(req *models.ChatCompletionRequest) bool
	ChatCompletionViaResponses(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
	StreamChatCompletionViaResponses(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)
}

// TranslationProvider is implemented by providers that support audio translation.
type TranslationProvider interface {
	CreateTranslation(ctx context.Context, req *models.TranslationRequest) (*models.TranslationResponse, error)
}

// RerankProvider is implemented by providers that support document reranking.
type RerankProvider interface {
	Rerank(ctx context.Context, req *models.RerankRequest) (*models.RerankResponse, error)
}

// AssistantsProvider is implemented by providers that support the OpenAI Assistants API.
type AssistantsProvider interface {
	// ProxyAssistantsRequest forwards a non-streaming Assistants API request.
	// The path is the full API path (e.g., "/v1/assistants", "/v1/threads/thread_abc/runs").
	// Returns the raw response body, HTTP status code, selected response headers, and any error.
	ProxyAssistantsRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) (respBody []byte, statusCode int, respHeaders http.Header, err error)

	// StreamAssistantsRequest forwards a streaming Assistants API request.
	// Returns an io.ReadCloser for the SSE stream. The caller must close it.
	StreamAssistantsRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) (stream io.ReadCloser, statusCode int, respHeaders http.Header, err error)
}

// AnthropicNativeProvider is implemented by providers that support the native Anthropic Messages API.
type AnthropicNativeProvider interface {
	// CreateAnthropicMessage sends a raw Anthropic Messages API request.
	CreateAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) (respBody []byte, statusCode int, respHeaders http.Header, err error)

	// CountAnthropicTokens sends a raw Anthropic count_tokens request.
	CountAnthropicTokens(ctx context.Context, reqBody []byte, headers map[string]string) (respBody []byte, statusCode int, respHeaders http.Header, err error)

	// StreamAnthropicMessage sends a streaming Anthropic Messages API request.
	StreamAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) (stream io.ReadCloser, statusCode int, err error)
}

// GenAINativeProvider is implemented by providers that support the native Google GenAI API.
type GenAINativeProvider interface {
	// GenerateContent sends a raw Google GenAI generateContent request.
	GenerateContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) (respBody []byte, statusCode int, respHeaders http.Header, err error)

	// StreamGenerateContent sends a streaming Google GenAI request.
	StreamGenerateContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) (stream io.ReadCloser, statusCode int, err error)

	// GenAICountTokens sends a countTokens request.
	GenAICountTokens(ctx context.Context, model string, reqBody []byte, headers map[string]string) (respBody []byte, statusCode int, respHeaders http.Header, err error)

	// EmbedContent sends an embedContent request.
	EmbedContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) (respBody []byte, statusCode int, respHeaders http.Header, err error)
}

// SearchProvider is implemented by providers that support web search.
type SearchProvider interface {
	Search(ctx context.Context, req *models.SearchRequest) (*models.SearchResponse, error)
}

// OCRProvider is implemented by providers that support optical character recognition.
type OCRProvider interface {
	OCR(ctx context.Context, req *models.OCRRequest) (*models.OCRResponse, error)
}

// VideoProvider is implemented by providers that support video generation.
type VideoProvider interface {
	SubmitVideo(ctx context.Context, req *models.VideoGenerationRequest) (*models.VideoSubmitResponse, error)
	GetVideoStatus(ctx context.Context, providerJobID string) (*models.VideoStatusResponse, error)
	GetVideoContent(ctx context.Context, providerJobID string, variantIndex int) (contentURL string, err error)
	CancelVideo(ctx context.Context, providerJobID string) error
}

// RealtimeProvider is implemented by providers that support WebSocket-based realtime API.
type RealtimeProvider interface {
	RealtimeURL(model string) (string, error)
	RealtimeHeaders(model string) (http.Header, error)
	RealtimeSubprotocols() []string
}

// SpeechRelayProvider is implemented by speech vendors reached over their own streaming
// WebSocket APIs.
type SpeechRelayProvider interface {
	// Vendor names the vendor whose API is served, at /{vendor}/...
	Vendor() string
	// Open prepares the upstream connection and meter for one vendor path, query and headers.
	Open(path string, query url.Values, header http.Header) (*speech.Session, error)
}

// VectorStoresProvider is implemented by providers that support the OpenAI Vector Stores API.
type VectorStoresProvider interface {
	// ProxyVectorStoresRequest forwards a Vector Stores API request.
	// No streaming, no OpenAI-Beta header needed (GA API).
	ProxyVectorStoresRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) (respBody []byte, statusCode int, respHeaders http.Header, err error)
}

// SystemOneProvider is implemented by providers that serve structured
// decisions in the System One format. The request body is forwarded as is.
type SystemOneProvider interface {
	SystemOne(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error)
}

// DecisionsProvider is implemented by providers that serve OpenAI's
// Decisions API. The request body is forwarded as is.
type DecisionsProvider interface {
	CreateDecision(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error)
}

// VercelSystemOneProvider is implemented by an OpenAI-format provider pointing
// at Vercel AI Gateway, which exposes TypeSafe System One at
// POST {base_url}/typesafe/v1/systemone. Kept separate from SystemOneProvider
// so OpenAI Decisions routing (decisionFormatOf) never misclassifies OpenAI
// providers as System One.
type VercelSystemOneProvider interface {
	IsVercelAPI() bool
	VercelSystemOne(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error)
}
