package openai

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"mime/multipart"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// Provider implements the Provider interface for OpenAI-compatible APIs.
type Provider struct {
	id                 string
	baseURL            string
	pathPrefix         string
	apiKey             string
	headers            common.HeaderDefaults
	httpClient         *http.Client
	decisionHTTPClient *http.Client
	slots              *admission.Limiter
	// openAIAPI reports whether baseURL points at the official OpenAI API, whose
	// max_tokens/max_completion_tokens handling differs from other OpenAI-format
	// upstreams. See normalizeMaxTokens.
	openAIAPI bool
	// Explicitly typed OpenRouter proxies use the same continuation format.
	openRouterAPI bool
	// managed reports whether this provider serves FutureAGI-credentialed traffic.
	managed bool
	// vercelAPI reports whether this provider is configured for Vercel AI Gateway.
	vercelAPI bool
	// configType is the provider config's type ("deepinfra", "openrouter", …),
	// "" when the config sets none.
	configType string
	// askedReasoningBack has the models whose server has asked for the field
	// reasoning_content of earlier turns (reasoning_back.go).
	askedReasoningBack sync.Map
	// baseURLHost is base_url's hostname, lower-cased, without a trailing dot.
	baseURLHost string
	// ignoreProviderCost is the config's ignore_provider_cost.
	ignoreProviderCost bool
	passUnknownOptions bool // MediaOptions
}

// officialAPIHost is the host of the official OpenAI API. Other upstreams speak
// the same wire format but not the same parameter contract.
const officialAPIHost = "api.openai.com"

// officialAPIRegions are the domain prefixes of the official API's regional hosts,
// such as eu.api.openai.com: OpenAI's guide "Data residency", read on 25 December
// 2026. Each one is named, so that no other host counts as the official API.
var officialAPIRegions = []string{"us", "eu", "au", "ca", "jp", "in", "sg", "kr", "gb", "ae"}

// Image-generation deltas carry whole base64 images rather than text-sized
// tokens. Match the non-streaming response budget while retaining a hard per-
// line bound (including the newline); the scanner still starts with only 64 KiB.
const maxChatCompletionStreamTokenBytes = 10 * 1024 * 1024

// isOfficialAPI reports whether baseURL points at the official OpenAI API.
func isOfficialAPI(baseURL string) bool {
	u, err := url.Parse(baseURL)
	if err != nil {
		return false
	}
	return IsOfficialHost(u.Hostname())
}

// IsOfficialHost reports whether host is the official OpenAI API or one of its
// regional hosts.
func IsOfficialHost(host string) bool {
	host = strings.ToLower(host)
	region, regional := strings.CutSuffix(host, "."+officialAPIHost)
	return host == officialAPIHost || regional && slices.Contains(officialAPIRegions, region)
}

// New creates a new OpenAI-compatible provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	headers, err := common.NewHeaderDefaults(cfg.Headers)
	if err != nil {
		return nil, err
	}
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 60 * time.Second
	}

	// max_concurrent, conn_pool_size and queue_timeout come resolved from the
	// registry (local or remote defaults); admission and these defaults cover
	// an instance built from a config that left them unset.
	poolSize := cfg.ConnPoolSize
	if poolSize <= 0 {
		poolSize = admission.DefaultConnPoolSize
	}

	if cfg.SkipTLS {
		slog.Warn("TLS verification disabled for provider", "provider", id)
	}
	newClient := func(cfg config.ProviderConfig) *http.Client {
		var tlsConfig *tls.Config
		if cfg.SkipTLS {
			tlsConfig = &tls.Config{InsecureSkipVerify: true} //nolint:gosec // user-opted skip
		}
		transport := answer.Transport(&http.Transport{
			MaxIdleConns:        poolSize,
			MaxIdleConnsPerHost: poolSize,
			IdleConnTimeout:     90 * time.Second,
			ForceAttemptHTTP2:   true,
			DialContext:         cfg.DialContext,
			Proxy:               cfg.Proxy,
			TLSClientConfig:     tlsConfig,
		})
		return &http.Client{Transport: transport, Timeout: timeout, CheckRedirect: common.ProviderCheckRedirect(cfg.Headers)}
	}
	client := newClient(cfg)
	decisionClient := client
	if cfg.DecisionProxy != nil || cfg.DecisionDialContext != nil {
		decision := cfg
		if cfg.DecisionProxy != nil {
			decision.Proxy = cfg.DecisionProxy
		}
		if cfg.DecisionDialContext != nil {
			decision.DialContext = cfg.DecisionDialContext
		}
		decisionClient = newClient(decision)
	}

	return &Provider{
		id:                 id,
		baseURL:            strings.TrimRight(cfg.BaseURL, "/"),
		pathPrefix:         cfg.EffectiveAPIPathPrefix(),
		apiKey:             cfg.APIKey,
		headers:            headers,
		httpClient:         client,
		decisionHTTPClient: decisionClient,
		slots:              admission.New(id, cfg.MaxConcurrent, cfg.QueueTimeout),
		openAIAPI:          isOfficialAPI(cfg.BaseURL),
		openRouterAPI:      cfg.Type == "openrouter",
		managed:            cfg.Managed,
		vercelAPI:          config.IsVercel(cfg.Type) || isVercelHost(cfg.BaseURL),
		configType:         cfg.Type,
		baseURLHost:        hostname(cfg.BaseURL),
		ignoreProviderCost: cfg.IgnoreProviderCost,
		passUnknownOptions: cfg.PassUnknownOptions,
	}, nil
}

// hostname is baseURL's hostname, lower-cased and without a trailing dot, or
// "" when baseURL does not parse.
func hostname(baseURL string) string {
	u, err := url.Parse(baseURL)
	if err != nil {
		return ""
	}
	return strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
}

// chatOnlyCompatHosts are OpenAI-compatible hosts that serve /chat/completions
// without exposing the legacy /completions endpoint and reject the OpenAI
// top-level `metadata` field on chat requests.
var chatOnlyCompatHosts = []string{
	"api.groq.com",
	"api.mistral.ai",
	"api.perplexity.ai",
	"api.cohere.com",
	"api.cohere.ai",
	"generativelanguage.googleapis.com",
}

// chatOnlyCompatTypes are provider config types for those chat-only upstreams
// when base_url points at a proxy or test server.
var chatOnlyCompatTypes = map[string]bool{
	"groq":       true,
	"mistral":    true,
	"perplexity": true,
	"cohere":     true,
	"google":     true,
	"gemini":     true,
}

func (p *Provider) isChatOnlyCompat() bool {
	if chatOnlyCompatTypes[strings.ToLower(strings.TrimSpace(p.configType))] {
		return true
	}
	for _, host := range chatOnlyCompatHosts {
		if p.baseURLHost == host || strings.HasSuffix(p.baseURLHost, "."+host) {
			return true
		}
	}
	return false
}

// SupportsNativeTextCompletion reports whether this OpenAI-compatible upstream
// serves the legacy /v1/completions endpoint. Chat-only upstreams return false
// so /v1/completions translates to chat completions consistently for both
// streaming and non-streaming requests.
func (p *Provider) SupportsNativeTextCompletion() bool {
	return !p.isChatOnlyCompat()
}

// acceptsMessagePrefix reports whether the upstream documents `prefix` on a
// message: Mistral, and DeepSeek on its beta base URL only.
func (p *Provider) acceptsMessagePrefix() bool {
	switch p.baseURLHost {
	case "api.deepseek.com":
		return strings.Contains(p.endpoint("/v1/chat/completions"), "/beta/")
	}
	return p.isMistral()
}

func (p *Provider) resolveUpstreamModel(model string) string {
	model = resolveModelName(model)
	if p.openAIAPI && p.id != "" {
		if rest, ok := strings.CutPrefix(model, p.id+"/"); ok && rest != "" && !strings.Contains(rest, "/") {
			return rest
		}
	}
	return model
}

// prepareChatRequest builds the per-dispatch outbound request copy without
// mutating the caller's request (which may be reused across retries/fallbacks).
func (p *Provider) prepareChatRequest(req *models.ChatCompletionRequest, stream bool) models.ChatCompletionRequest {
	reqCopy := common.ChatRequestForUpstream(req, p.UsesOpenRouter())
	reqCopy.Model = p.resolveUpstreamModel(req.Model)
	reqCopy.Stream = stream
	p.normalizeMaxTokens(&reqCopy)
	if p.openAIAPI {
		reqCopy.Messages = common.WithJSONWord(req, reqCopy.Messages)
	}
	if asksForMore(req) && p.isAt("groq", groqHost) {
		reqCopy.N = nil
	}
	if p.isGroq() {
		for _, message := range reqCopy.Messages {
			if message.Role == "assistant" && message.ReasoningContent != "" {
				reqCopy.Messages = slices.Clone(reqCopy.Messages)
				for j := range reqCopy.Messages {
					if reqCopy.Messages[j].Role == "assistant" {
						reqCopy.Messages[j].ReasoningContent = ""
					}
				}
				break
			}
		}
		p.normalizeGroqThinking(&reqCopy)
	}
	if p.acceptsMessagePrefix() {
		for i := range req.Messages {
			if req.Messages[i].Prefix { // so the copy has a list of its own
				reqCopy.Messages[i].Prefix = true
			}
		}
	}
	if p.wantsReasoningBack(reqCopy.Model) && !thinkingIsOff(&reqCopy) {
		fillReasoning(&reqCopy)
	}
	if p.isMistral() {
		giveThinkingBack(&reqCopy)
	}
	if p.isChatOnlyCompat() {
		if _, hasMeta := reqCopy.Extra["metadata"]; hasMeta {
			extra := make(map[string]json.RawMessage, len(reqCopy.Extra)-1)
			for k, v := range reqCopy.Extra {
				if k != "metadata" {
					extra[k] = v
				}
			}
			reqCopy.Extra = extra
		}
	}
	return reqCopy
}

// normalizeMaxTokens rewrites max_tokens to max_completion_tokens for the official
// OpenAI API, which rejects max_tokens on reasoning models but accepts
// max_completion_tokens on every chat model. Setting both is also rejected, so
// max_tokens is always cleared.
//
// Deliberately keyed on the upstream, not the model name: the set of models that
// reject max_tokens keeps growing, while "the official API accepts
// max_completion_tokens" has held for every model. Other OpenAI-format upstreams
// (vLLM, Ollama, and other self-hosted servers) are left untouched — several only
// understand max_tokens.
//
// Operates on the caller's copy; the original request is never modified.
func (p *Provider) normalizeMaxTokens(req *models.ChatCompletionRequest) {
	if !p.openAIAPI || req.MaxTokens == nil {
		return
	}
	if req.MaxCompletionTokens == nil {
		req.MaxCompletionTokens = req.MaxTokens
	}
	req.MaxTokens = nil
}

// endpoint builds a full upstream URL for a path like "/v1/ocr", swapping the
// assumed "/v1" for whatever version segment this provider actually uses.
func (p *Provider) endpoint(path string) string {
	return config.JoinEndpoint(p.baseURL, p.pathPrefix, path)
}

func (p *Provider) ID() string { return p.id }

// Address is where the requests go, for what is remembered of it.
func (p *Provider) Address() string { return p.baseURL }

// UsesOpenRouter describes this instance's continuation representation, not
// the billing mode or another provider configuration with the same ID.
func (p *Provider) UsesOpenRouter() bool { return p.openRouterAPI || p.IsOpenRouter() }

// ConfiguredType is the type the provider's config records, or "".
func (p *Provider) ConfiguredType() string { return p.configType }

// BaseURLHost is the hostname of the provider's base_url, lower-cased.
func (p *Provider) BaseURLHost() string { return p.baseURLHost }

// OutputLimitVendor implements providers.OutputLimitVendor.
func (p *Provider) OutputLimitVendor() string {
	return common.VendorAt(p.baseURL, "openai", officialAPIHost, "."+officialAPIHost)
}

// DocumentsAnswerSchemas implements providers.DocumentsAnswerSchemas, for the APIs of
// OpenAI's form whose pages say that chat completions take a json_schema.
func (p *Provider) DocumentsAnswerSchemas() bool {
	return p.OutputLimitVendor() != "" || // https://developers.openai.com/api/docs/guides/structured-outputs
		common.VendorAt(p.baseURL, "other",
			"api.mistral.ai", "api.eu.mistral.ai", // https://docs.mistral.ai/capabilities/structured_output/custom
			"api.groq.com",                        // https://console.groq.com/docs/structured-outputs
			"api.cerebras.ai",                     // https://inference-docs.cerebras.ai/capabilities/structured-outputs
			"api.x.ai",                            // https://docs.x.ai/docs/guides/structured-outputs
			"openrouter.ai",                       // https://openrouter.ai/docs/guides/features/structured-outputs
			"api.together.xyz", "api.together.ai", // https://docs.together.ai/docs/json-mode
			"api.fireworks.ai", // https://docs.fireworks.ai/structured-responses/structured-response-formatting
		) != ""
}

// IgnoresProviderCost reports the config's ignore_provider_cost.
func (p *Provider) IgnoresProviderCost() bool { return p.ignoreProviderCost }

// ClientTimeout reports the timeout on this provider's HTTP client. It bounds
// the whole exchange, a streamed body included, so it is a hard ceiling on any
// request this provider serves.
func (p *Provider) ClientTimeout() time.Duration { return p.httpClient.Timeout }

// acquireSemaphore takes one of the entry's upstream slots. Its error, a
// provider_busy 503 once the queue wait ends or a gateway timeout when ctx
// ends first, is the call's answer: nothing was sent upstream.
func (p *Provider) acquireSemaphore(ctx context.Context) error {
	return p.slots.Acquire(ctx)
}

func (p *Provider) releaseSemaphore(ctx context.Context) {
	p.slots.Release(ctx)
}

// Admission is the instance's upstream slots (providers.SlotHolder).
func (p *Provider) Admission() *admission.Limiter { return p.slots }

// Through sends p's calls over rt and counts them against slots, for a host that
// serves chat completions at addresses and with a credential of its own (Vertex AI). The
// owner of slots closes them.
func (p *Provider) Through(rt http.RoundTripper, slots *admission.Limiter) {
	p.slots.Close()
	p.httpClient.Transport = rt
	p.slots = slots
}

// OCR forwards a /v1/ocr request to the provider's upstream. Used for
// Mistral (which serves POST https://api.mistral.ai/v1/ocr) when aliased to
// the openai-compat provider via the mistral preset. Returns the response
// body parsed into the shared OCRResponse shape.
func (p *Provider) OCR(ctx context.Context, req *models.OCRRequest) (*models.OCRResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	body, err := json.Marshal(req)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/ocr"), bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating request: %v", err))
	}
	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 25*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, p.endpointError("OCR", resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var out models.OCRResponse
	if err := answer.Unmarshal(ctx, respBody, &out); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing provider response: %v", err))
	}
	return &out, nil
}

// TextCompletion sends a legacy /v1/completions request upstream, passing the
// body through verbatim. This is required for legacy-only models like
// gpt-3.5-turbo-instruct, davinci-002, babbage-002 — they reject requests to
// /v1/chat/completions with the "not a chat model" error.
func (p *Provider) TextCompletion(ctx context.Context, req *models.CompletionRequest) (*models.CompletionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	reqCopy := *req
	reqCopy.Model = p.resolveUpstreamModel(req.Model)
	reqCopy.Stream = false

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/completions"), bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var result models.CompletionResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing provider response: %v", err))
	}
	return &result, nil
}

// StreamTextCompletion streams a legacy /v1/completions request upstream for
// plain-completions-only models (gpt-3.5-turbo-instruct, davinci-002, babbage-002).
func (p *Provider) StreamTextCompletion(ctx context.Context, req *models.CompletionRequest) (<-chan models.CompletionStreamChunk, <-chan error) {
	snapshot := *req
	chunks := make(chan models.CompletionStreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errs)

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- err
			return
		}
		defer p.releaseSemaphore(ctx)

		reqCopy := snapshot
		reqCopy.Model = p.resolveUpstreamModel(snapshot.Model)
		reqCopy.Stream = true
		reqCopy.StreamOptions = &models.StreamOptions{IncludeUsage: true}

		body, err := json.Marshal(&reqCopy)
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
			return
		}

		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/completions"), bytes.NewReader(body))
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("creating request: %v", err))
			return
		}

		httpReq.Header.Set("Content-Type", "application/json")
		httpReq.Header.Set("Accept", "text/event-stream")
		if credential := p.credential(ctx); credential != "" {
			httpReq.Header.Set("Authorization", "Bearer "+credential)
		}

		resp, err := p.doStream(httpReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("provider request timed out")
			} else {
				errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %s", common.TransportCause(err)))
			}
			return
		}
		defer resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024+1))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("reading error response: %v", readErr))
				return
			}
			errs <- p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
			return
		}

		models.MarkStreamAccepted(ctx)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), maxChatCompletionStreamTokenBytes)
		var sawFinishReason, sawOutput bool
		var end common.StreamEnd

		for scanner.Scan() {
			line := scanner.Text()
			if line == "" || !strings.HasPrefix(line, "data:") {
				continue
			}
			data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
			if data == "[DONE]" {
				return
			}
			if err := answer.Check(data); err != nil {
				errs <- common.ReadError(err, 0, "stream read")
				return
			}

			var chunk models.CompletionStreamChunk
			var failure *models.APIError
			var parseErr error
			answer.EventInTurn(ctx, len(data), func() {
				chunk, failure, parseErr = completionEvent([]byte(data), p.apiKey, p.credential(ctx))
			})
			if failure != nil {
				errs <- failure
				return
			}
			if parseErr != nil {
				slog.Warn("failed to parse completion stream chunk",
					models.ErrorTypeAttr(parseErr),
					"provider", p.id,
				)
				continue
			}
			end.SeesCompletion(&chunk)
			for _, c := range chunk.Choices {
				if c.FinishReason != nil && *c.FinishReason != "" {
					sawFinishReason = true
				}
				if c.Text != "" {
					sawOutput = true
				}
			}

			select {
			case chunks <- chunk:
			case <-ctx.Done():
				return
			}
		}

		if err := scanner.Err(); err != nil {
			if end.ReadFailed(ctx, err) {
				if errors.Is(err, bufio.ErrTooLong) {
					errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("stream read: %v", err))
				} else {
					errs <- common.ReadError(err, 0, "stream read")
				}
			}
			return
		}
		if ctx.Err() == nil && sawOutput && !sawFinishReason {
			errs <- models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream ended before completing")
		}
	}()

	return chunks, errs
}

// ChatCompletion sends a non-streaming chat completion request.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	// Decided here, so every caller gets it: the chat handlers, failover and
	// model fallbacks, async jobs, scheduled completions, batches, the traffic
	// mirror and the routes that translate their own dialect into a chat
	// request. See ChatNeedsResponses.
	if apiErr := p.UnsupportedChatRoute(req); apiErr != nil {
		return nil, apiErr
	}
	if p.ChatNeedsResponses(req) {
		return p.ChatCompletionViaResponses(ctx, req)
	}
	if p.ChatNeedsCompletions(req) {
		return p.ChatCompletionViaCompletions(ctx, req)
	}
	prepared, policyErr := common.PrepareDirectToolPolicy(req, common.ToolPolicySupport{Provider: "openai", ParallelCalls: true, RequiredChoice: true, NamedChoice: true, NoneChoice: true})
	if policyErr != nil {
		return nil, policyErr
	}
	req = prepared

	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	var result *models.ChatCompletionResponse
	err := p.withReasoningBack(ctx, req, func(ctx context.Context, filled bool) (err error) {
		result, err = p.sendChat(ctx, req, filled)
		return err
	})
	if err != nil {
		return nil, err
	}
	return result, nil
}

// sendChat is one request of ChatCompletion.
func (p *Provider) sendChat(ctx context.Context, req *models.ChatCompletionRequest, filled bool) (*models.ChatCompletionResponse, error) {
	// Project continuation state and upstream-specific parameters for this selected instance.
	reqCopy := p.prepareChatRequest(req, false)
	if filled {
		fillReasoning(&reqCopy)
	}
	actualModel := reqCopy.Model

	body, err := reqCopy.MarshalJSON()
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/chat/completions"), bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1) // 10MB limit
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.chatProviderError(actualModel, resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var result models.ChatCompletionResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing provider response: %v", err))
	}

	if p.thinksOutsideOutput() {
		result.Usage.CountThinkingAsOutput(true)
	}

	if len(result.Choices) == 0 {
		if errStatus, ok := embeddedErrorStatus(result.Extra); ok {
			return nil, p.chatProviderError(actualModel, errStatus, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
		}
	}

	for i := range result.Choices {
		msg := &result.Choices[i].Message
		if p.isGroq() && msg.ReasoningContent == "" && msg.Reasoning != "" {
			msg.ReasoningContent = msg.Reasoning
		}
		if p.isMistral() && len(msg.Content) > 0 && bytes.HasPrefix(bytes.TrimSpace(msg.Content), []byte("[")) {
			ex := models.ExtractContentParts(msg.Content)
			if ex.Reasoning != "" && msg.ReasoningContent == "" {
				msg.ReasoningContent = ex.Reasoning
			}
		}
	}

	return &result, nil
}

// embeddedErrorStatus reports whether an HTTP 200 chat response without choices
// carries a top-level JSON "error" object, returning its HTTP error status code
// (400-599) when present or 502 Bad Gateway otherwise.
func embeddedErrorStatus(extra map[string]json.RawMessage) (int, bool) {
	raw, ok := extra["error"]
	if !ok {
		return 0, false
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return 0, false
	}
	var env struct {
		Code json.RawMessage `json:"code"`
	}
	if err := json.Unmarshal(trimmed, &env); err != nil {
		return 0, false
	}
	if len(env.Code) > 0 {
		var code int
		if err := json.Unmarshal(env.Code, &code); err == nil && code >= 400 && code <= 599 {
			return code, true
		}
		var codeStr string
		if err := json.Unmarshal(env.Code, &codeStr); err == nil {
			if n, err := strconv.Atoi(strings.TrimSpace(codeStr)); err == nil && n >= 400 && n <= 599 {
				return n, true
			}
		}
	}
	return http.StatusBadGateway, true
}

// openChatStream is one request of StreamChatCompletion. Its answer is the stream.
func (p *Provider) openChatStream(ctx context.Context, req *models.ChatCompletionRequest, filled bool) (*http.Response, error) {
	reqCopy := p.prepareChatRequest(req, true)
	if filled {
		fillReasoning(&reqCopy)
	}
	actualModel := reqCopy.Model
	// Always collect accounting evidence, independently of whether the
	// caller opted into usage chunks. Replace only the outbound copy's
	// options; never mutate the caller's shared StreamOptions pointer.
	reqCopy.StreamOptions = &models.StreamOptions{IncludeUsage: true}

	body, err := reqCopy.MarshalJSON()
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/chat/completions"), bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.doStream(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %s", common.TransportCause(err)))
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024+1))
		if readErr != nil {
			return nil, models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("provider error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return nil, p.chatProviderError(actualModel, resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}
	return resp, nil
}

// maxGenerationIDBytes is far above the length of OpenRouter's ids.
const maxGenerationIDBytes = 256

// StreamChatCompletion sends a streaming chat completion request.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	if apiErr := p.UnsupportedChatRoute(req); apiErr != nil {
		chunks := make(chan models.StreamChunk)
		errs := make(chan error, 1)
		close(chunks)
		errs <- apiErr
		close(errs)
		return chunks, errs
	}
	// Capture routing fields before returning, not after the goroutine waits
	// for admission. Nested payloads remain read-only for the call's lifetime.
	snapshot := *req
	req = &snapshot
	// As in ChatCompletion: every streaming caller gets the Responses route.
	if p.ChatNeedsResponses(req) {
		return p.StreamChatCompletionViaResponses(ctx, req)
	}
	if p.ChatNeedsCompletions(req) {
		return p.StreamChatCompletionViaCompletions(ctx, req)
	}
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errs)

		prepared, policyErr := common.PrepareDirectToolPolicy(req, common.ToolPolicySupport{Provider: "openai", ParallelCalls: true, RequiredChoice: true, NamedChoice: true, NoneChoice: true})
		if policyErr != nil {
			errs <- policyErr
			return
		}
		req = prepared

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- err
			return
		}
		defer p.releaseSemaphore(ctx)

		var resp *http.Response
		err := p.withReasoningBack(ctx, req, func(next context.Context, filled bool) (err error) {
			ctx = next // what is read below belongs to the request that is answered
			resp, err = p.openChatStream(ctx, req, filled)
			return err
		})
		if err != nil {
			errs <- err
			return
		}
		defer resp.Body.Close()

		if id := resp.Header.Get("X-Generation-Id"); id != "" && len(id) <= maxGenerationIDBytes && p.UsesOpenRouter() {
			models.MarkStreamCostLookup(ctx, models.CostLookup{GenerationID: id, Credential: p.InclusiveCredentialIdentity(ctx)})
		}
		models.MarkStreamAccepted(ctx)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), maxChatCompletionStreamTokenBytes)
		var sawFinishReason, sawOutput bool
		var end common.StreamEnd
		var thinking *streamedThinking
		if p.thinksOutsideOutput() {
			thinking = newStreamedThinking(req)
		}

		for scanner.Scan() {
			line := scanner.Text()

			if line == "" {
				continue
			}

			if !strings.HasPrefix(line, "data:") {
				continue
			}

			data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))

			if data == "[DONE]" {
				return
			}
			if err := answer.Check(data); err != nil {
				errs <- common.ReadError(err, 0, "stream read")
				return
			}

			var chunk, evidence models.StreamChunk
			var failure *models.APIError
			var err error
			answer.EventInTurn(ctx, len(data), func() {
				chunk, failure, evidence, err = common.ChatEvent([]byte(data), func(data []byte) (*models.APIError, models.StreamChunk) {
					return streamErrorEnvelope(data, p.apiKey, p.credential(ctx))
				})
			})
			if failure != nil {
				if evidence.Usage != nil || evidence.UpstreamProvider != "" || evidence.ID != "" || evidence.Model != "" {
					select {
					case chunks <- evidence:
					case <-ctx.Done():
						return
					}
				}
				errs <- failure
				return
			}
			if err != nil {
				slog.Warn("failed to parse stream chunk",
					models.ErrorTypeAttr(err),
					"provider", p.id,
				)
				continue
			}
			end.Sees(&chunk)
			if thinking != nil {
				thinking.count(&chunk)
			}
			for i := range chunk.Choices {
				c := &chunk.Choices[i]
				if p.isGroq() && c.Delta.ReasoningContent == nil && c.Delta.Reasoning != nil && *c.Delta.Reasoning != "" {
					v := *c.Delta.Reasoning
					c.Delta.ReasoningContent = &v
				}
				if c.FinishReason != nil && *c.FinishReason != "" {
					sawFinishReason = true
				}
				if (c.Delta.Content != nil && *c.Delta.Content != "") ||
					(c.Delta.Refusal != nil && *c.Delta.Refusal != "") ||
					(c.Delta.ReasoningContent != nil && *c.Delta.ReasoningContent != "") ||
					(c.Delta.Reasoning != nil && *c.Delta.Reasoning != "") ||
					len(c.Delta.Images) > 0 || c.Delta.CallBytes() > 0 {
					sawOutput = true
				}
			}

			select {
			case chunks <- chunk:
			case <-ctx.Done():
				return
			}
			answer.Taken(ctx, chunks, len(data))
		}

		if err := scanner.Err(); err != nil {
			if end.ReadFailed(ctx, err) {
				if errors.Is(err, bufio.ErrTooLong) {
					errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("stream read: %v", err))
				} else {
					errs <- common.ReadError(err, 0, "stream read")
				}
			}
			return
		}
		// Clean EOF without [DONE]:
		// - Streams that closed before sending any model output are left to
		//   waitForManagedStreamStart / awaitCanonicalStreamStart so pre-output
		//   clean closes stay void (502) rather than network-drop (provider_0).
		// - OpenAI-compatible upstreams that emitted the finish_reason of every
		//   choice without a trailing [DONE] sentinel still complete normally.
		// - Clean EOF without [DONE] while a choice has no finish_reason fails,
		//   also when another choice has one.
		if ctx.Err() == nil && (sawOutput || sawFinishReason) && !end.Complete() {
			errs <- models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream ended before completing")
		}
	}()

	return chunks, errs
}

// ListModels returns available models from this provider.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	httpReq, err := http.NewRequestWithContext(ctx, "GET", p.endpoint("/v1/models"), nil)
	if err != nil {
		return nil, err
	}

	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("list models returned status %d", resp.StatusCode)
	}

	var result models.ModelListResponse
	if err := answer.Decode(resp.Body, common.MaxModelListBytes, &result); err != nil {
		return nil, err
	}

	return result.Data, nil
}

func preSendAPIError(err error) error {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		cp := *apiErr
		cp.ProviderRejected = true
		return &cp
	}
	return err
}

func preSendInternalError(msg string) *models.APIError {
	apiErr := models.ErrInternal(msg)
	apiErr.ProviderRejected = true
	return apiErr
}

// CreateImage sends an image generation request (DALL-E).
func (p *Provider) CreateImage(ctx context.Context, req *models.ImageRequest) (*models.ImageResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, preSendAPIError(err)
	}
	defer p.releaseSemaphore(ctx)

	reqCopy := *req
	reqCopy.Model = resolveModelName(req.Model)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("marshaling image request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/images/generations"), bytes.NewReader(body))
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("creating image request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("image request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("image request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading image response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.endpointError("image generation", resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var result models.ImageResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing image response: %v", err))
	}

	return &result, nil
}

// CreateSpeech sends a text-to-speech request and returns an audio stream.
func (p *Provider) CreateSpeech(ctx context.Context, req *models.SpeechRequest) (io.ReadCloser, string, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, "", preSendAPIError(err)
	}
	// NOTE: semaphore is released when the caller closes the returned ReadCloser.

	reqCopy := *req
	reqCopy.Model = resolveModelName(req.Model)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, "", preSendInternalError(fmt.Sprintf("marshaling speech request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/audio/speech"), bytes.NewReader(body))
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, "", preSendInternalError(fmt.Sprintf("creating speech request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.doStream(httpReq)
	if err != nil {
		p.releaseSemaphore(ctx)
		if common.TimedOut(ctx, err) {
			return nil, "", models.ErrGatewayTimeout("speech request timed out")
		}
		return nil, "", models.ErrUpstreamProvider(0, fmt.Sprintf("speech request failed: %s", common.TransportCause(err)))
	}

	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		p.releaseSemaphore(ctx)
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024+1))
		if len(respBody) > 1024*1024 {
			respBody = []byte(`{"error":{"message":"The provider returned an error whose details are not shown."}}`)
		}
		if readErr != nil {
			return nil, "", models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("speech error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return nil, "", p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	contentType := resp.Header.Get("Content-Type")
	if contentType == "" {
		contentType = "audio/mpeg"
	}

	// Wrap the body to release semaphore on close.
	return &semaphoreReadCloser{ReadCloser: resp.Body, release: func() { p.releaseSemaphore(ctx) }}, contentType, nil
}

// semaphoreReadCloser wraps an io.ReadCloser to release a semaphore on Close.
type semaphoreReadCloser struct {
	io.ReadCloser
	release func()
}

func (s *semaphoreReadCloser) Close() error {
	err := s.ReadCloser.Close()
	s.release()
	return err
}

// CreateTranscription sends an audio transcription request (Whisper).
func (p *Provider) CreateTranscription(ctx context.Context, req *models.TranscriptionRequest) (*models.TranscriptionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, preSendAPIError(err)
	}
	defer p.releaseSemaphore(ctx)

	// Build multipart form.
	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)

	// Add file field.
	fileName := req.FileName
	if fileName == "" {
		fileName = "audio.wav"
	}
	filePart, err := writer.CreateFormFile("file", fileName)
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("creating multipart file: %v", err))
	}
	if _, err := filePart.Write(req.FileData); err != nil {
		return nil, preSendInternalError(fmt.Sprintf("writing file data: %v", err))
	}

	// Add model field.
	writer.WriteField("model", resolveModelName(req.Model))

	// Add optional fields.
	if req.Language != "" {
		writer.WriteField("language", req.Language)
	}
	if req.Prompt != "" {
		writer.WriteField("prompt", req.Prompt)
	}
	if req.ResponseFormat != "" {
		writer.WriteField("response_format", req.ResponseFormat)
	}
	if req.Temperature != nil {
		writer.WriteField("temperature", fmt.Sprintf("%g", *req.Temperature))
	}
	for _, granularity := range req.TimestampGranularities {
		writer.WriteField("timestamp_granularities[]", granularity)
	}
	for _, name := range req.Options.Names() {
		for _, value := range req.Options[name] {
			writer.WriteField(name, value)
		}
	}

	if err := writer.Close(); err != nil {
		return nil, preSendInternalError(fmt.Sprintf("closing multipart writer: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/audio/transcriptions"), &buf)
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("creating transcription request: %v", err))
	}

	httpReq.Header.Set("Content-Type", writer.FormDataContentType())
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("transcription request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("transcription request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading transcription response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var result *models.TranscriptionResponse
	answer.InTurn(ctx, len(respBody), func() {
		result, err = models.NewTranscriptionResponse(respBody, resp.Header.Get("Content-Type"))
	})
	if err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing transcription response: %v", err))
	}
	return result, nil
}

// CreateResponse sends a Responses API request and returns the raw JSON response.
func (p *Provider) CreateResponse(ctx context.Context, reqBody []byte) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, preSendAPIError(err)
	}
	defer p.releaseSemaphore(ctx)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/responses"), bytes.NewReader(reqBody))
	if err != nil {
		return nil, 0, preSendInternalError(fmt.Sprintf("creating responses request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("responses request timed out")
		}
		return nil, 0, models.ErrUpstreamProvider(0, fmt.Sprintf("responses request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading responses body")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	return respBody, resp.StatusCode, nil
}

// StreamResponse sends a streaming Responses API request and returns the SSE stream.
func (p *Provider) StreamResponse(ctx context.Context, reqBody []byte) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, preSendAPIError(err)
	}
	// NOTE: semaphore is released when the caller closes the returned ReadCloser.

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/responses"), bytes.NewReader(reqBody))
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, 0, preSendInternalError(fmt.Sprintf("creating streaming responses request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.doStream(httpReq)
	if err != nil {
		p.releaseSemaphore(ctx)
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("streaming responses request timed out")
		}
		return nil, 0, models.ErrUpstreamProvider(0, fmt.Sprintf("streaming responses request failed: %s", common.TransportCause(err)))
	}

	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		p.releaseSemaphore(ctx)
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024+1))
		if len(respBody) > 1024*1024 {
			respBody = []byte(`{"error":{"message":"The provider returned an error whose details are not shown."}}`)
		}
		if readErr != nil {
			return nil, resp.StatusCode, models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("responses error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return nil, resp.StatusCode, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: func() { p.releaseSemaphore(ctx) }}, resp.StatusCode, nil
}

// CreateTranslation sends an audio translation request (Whisper — translates to English).
func (p *Provider) CreateTranslation(ctx context.Context, req *models.TranslationRequest) (*models.TranslationResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, preSendAPIError(err)
	}
	defer p.releaseSemaphore(ctx)

	// Build multipart form.
	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)

	// Add file field.
	fileName := req.FileName
	if fileName == "" {
		fileName = "audio.wav"
	}
	filePart, err := writer.CreateFormFile("file", fileName)
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("creating multipart file: %v", err))
	}
	if _, err := filePart.Write(req.FileData); err != nil {
		return nil, preSendInternalError(fmt.Sprintf("writing file data: %v", err))
	}

	// Add model field.
	writer.WriteField("model", resolveModelName(req.Model))

	// Add optional fields.
	if req.Prompt != "" {
		writer.WriteField("prompt", req.Prompt)
	}
	if req.ResponseFormat != "" {
		writer.WriteField("response_format", req.ResponseFormat)
	}
	if req.Temperature != nil {
		writer.WriteField("temperature", fmt.Sprintf("%g", *req.Temperature))
	}

	if err := writer.Close(); err != nil {
		return nil, preSendInternalError(fmt.Sprintf("closing multipart writer: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/audio/translations"), &buf)
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("creating translation request: %v", err))
	}

	httpReq.Header.Set("Content-Type", writer.FormDataContentType())
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("translation request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("translation request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading translation response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var result *models.TranscriptionResponse
	answer.InTurn(ctx, len(respBody), func() {
		result, err = models.NewTranscriptionResponse(respBody, resp.Header.Get("Content-Type"))
	})
	if err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing translation response: %v", err))
	}
	return result, nil
}

// CreateEmbedding sends an embedding request.
func (p *Provider) CreateEmbedding(ctx context.Context, req *models.EmbeddingRequest) (*models.EmbeddingResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, preSendAPIError(err)
	}
	defer p.releaseSemaphore(ctx)

	reqCopy := *req
	reqCopy.Model = resolveModelName(req.Model)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("marshaling embedding request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/embeddings"), bytes.NewReader(body))
	if err != nil {
		return nil, preSendInternalError(fmt.Sprintf("creating embedding request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("embedding request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("embedding request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading embedding response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	var result models.EmbeddingResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing embedding response: %v", err))
	}

	return &result, nil
}

// escapedPath is path, an Assistants or Vector Stores path, with each of its
// segments escaped as a URL path segment. The handlers build path from ids
// the caller sent, already decoded, so a '%', '?' or '#' in an id can neither
// break the URL nor change which path or query the upstream gets.
func escapedPath(path string) string {
	segments := strings.Split(path, "/")
	for i, segment := range segments {
		segments[i] = url.PathEscape(segment)
	}
	return strings.Join(segments, "/")
}

// baseURLUnreadable is what a request-build error names in place of a base
// URL whose scheme and host cannot be told apart from the rest of it.
const baseURLUnreadable = "the provider base URL"

// requestBuildError is the error for an Assistants or Vector Stores request,
// what, that could not be built on baseURL. The request URL did not parse,
// and the parse error quotes it whole, userinfo, port, path and query
// included, any of which can hold a credential: the error names the base URL
// by its scheme and host only (baseURLOrigin), and none of the parse error's
// text.
func requestBuildError(what, baseURL string) *models.APIError {
	return models.ErrInternal(fmt.Sprintf("creating %s request: base URL %s does not parse", what, baseURLOrigin(baseURL)))
}

// baseURLOrigin is baseURL as an error names it: its scheme and host,
// lower-cased, with no userinfo, port, path, query or fragment. The host is
// read from the authority alone: the text before the first "/", "?", "#" or
// "\", after its last "@". A base URL with an "@" past the authority, or a
// host holding a byte no host name does, is baseURLUnreadable.
func baseURLOrigin(baseURL string) string {
	scheme, rest, found := strings.Cut(strings.TrimSpace(baseURL), "://")
	if !found || !isURLScheme(scheme) {
		return baseURLUnreadable
	}
	authority := rest
	if end := strings.IndexAny(rest, `/?#\`); end >= 0 {
		authority = rest[:end]
	}
	if strings.LastIndexByte(rest, '@') >= len(authority) {
		// An "@" past the authority sits in a path, query or fragment, or in
		// a password that holds one of their delimiters; either way the text
		// after it is not known to be the host.
		return baseURLUnreadable
	}
	if at := strings.LastIndexByte(authority, '@'); at >= 0 {
		authority = authority[at+1:]
	}
	host := authority
	if strings.HasPrefix(host, "[") {
		end := strings.IndexByte(host, ']')
		if end < 0 {
			return baseURLUnreadable
		}
		host = host[:end+1]
	} else if colon := strings.IndexByte(host, ':'); colon >= 0 {
		host = host[:colon]
	}
	if !isHostText(host) {
		return baseURLUnreadable
	}
	return strings.ToLower(scheme) + "://" + strings.ToLower(host)
}

// isURLScheme reports whether s is a URL scheme: a letter, then letters,
// digits, "+", "-" or ".".
func isURLScheme(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		letter := c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z'
		if !letter && (i == 0 || !(c >= '0' && c <= '9' || c == '+' || c == '-' || c == '.')) {
			return false
		}
	}
	return s != ""
}

// isHostText reports whether host is a host name or an IPv4 address (letters,
// digits, ".", "-" and "_"), or an IPv6 address in brackets (hex digits, ":"
// and ".").
func isHostText(host string) bool {
	if host == "" {
		return false
	}
	if strings.HasPrefix(host, "[") {
		if len(host) < 3 || !strings.HasSuffix(host, "]") {
			return false
		}
		for i := 1; i < len(host)-1; i++ {
			c := host[i]
			if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f' || c >= 'A' && c <= 'F' || c == ':' || c == '.') {
				return false
			}
		}
		return true
	}
	for i := 0; i < len(host); i++ {
		c := host[i]
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c == '.' || c == '-' || c == '_') {
			return false
		}
	}
	return true
}

// ProxyAssistantsRequest forwards a non-streaming Assistants API request to OpenAI.
func (p *Provider) ProxyAssistantsRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, err
	}
	defer p.releaseSemaphore(ctx)

	upstreamURL := p.endpoint(escapedPath(path))
	if len(queryParams) > 0 {
		upstreamURL += "?" + queryParams.Encode()
	}

	var bodyReader io.Reader
	if body != nil {
		bodyReader = bytes.NewReader(body)
	}

	httpReq, err := http.NewRequestWithContext(ctx, method, upstreamURL, bodyReader)
	if err != nil {
		return nil, 0, nil, requestBuildError("assistants", p.baseURL)
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("OpenAI-Beta", "assistants=v2")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("assistants request timed out")
		}
		return nil, 0, nil, models.ErrUpstreamProvider(0, "assistants request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "assistants response")
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, resp.StatusCode, nil, p.assistantsError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	return respBody, resp.StatusCode, assistantsResponseHeaders(resp.Header), nil
}

// assistantsRelayHeaders are the upstream response headers an Assistants or
// Vector Stores call hands back to the gateway. The account's organization
// header is not among them: it describes the provider account, not the
// response. x-request-id is handed back for the gateway's own logs; the
// gateway answers the client with its own request id in its place.
var assistantsRelayHeaders = []string{"openai-processing-ms", "openai-version", "x-request-id"}

// assistantsResponseHeaders picks the relayed headers out of an upstream
// response's headers.
func assistantsResponseHeaders(upstream http.Header) http.Header {
	fwdHeaders := make(http.Header)
	for _, key := range assistantsRelayHeaders {
		if v := upstream.Get(key); v != "" {
			fwdHeaders.Set(key, v)
		}
	}
	return fwdHeaders
}

// StreamAssistantsRequest forwards a streaming Assistants API request to OpenAI.
func (p *Provider) StreamAssistantsRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) (io.ReadCloser, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, err
	}
	// NOTE: semaphore is released when the caller closes the returned ReadCloser.

	upstreamURL := p.endpoint(escapedPath(path))
	if len(queryParams) > 0 {
		upstreamURL += "?" + queryParams.Encode()
	}

	var bodyReader io.Reader
	if body != nil {
		bodyReader = bytes.NewReader(body)
	}

	httpReq, err := http.NewRequestWithContext(ctx, method, upstreamURL, bodyReader)
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, 0, nil, requestBuildError("streaming assistants", p.baseURL)
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	httpReq.Header.Set("OpenAI-Beta", "assistants=v2")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.doStream(httpReq)
	if err != nil {
		p.releaseSemaphore(ctx)
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("streaming assistants request timed out")
		}
		return nil, 0, nil, models.ErrUpstreamProvider(0, "streaming assistants request failed: "+common.NativeRelayFailure(err))
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		defer resp.Body.Close()
		p.releaseSemaphore(ctx)
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024+1))
		if len(respBody) > 1024*1024 {
			respBody = []byte(`{"error":{"message":"The provider returned an error whose details are not shown."}}`)
		}
		if readErr != nil {
			return nil, resp.StatusCode, nil, models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("assistants error (HTTP %d), failed to read body: %s", resp.StatusCode, common.RelayReadFailure(readErr)))
		}
		return nil, resp.StatusCode, nil, p.assistantsError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: func() { p.releaseSemaphore(ctx) }}, resp.StatusCode, assistantsResponseHeaders(resp.Header), nil
}

// ProxyVectorStoresRequest forwards a Vector Stores API request (no OpenAI-Beta header).
func (p *Provider) ProxyVectorStoresRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, err
	}
	defer p.releaseSemaphore(ctx)

	upstreamURL := p.endpoint(escapedPath(path))
	if len(queryParams) > 0 {
		upstreamURL += "?" + queryParams.Encode()
	}

	var bodyReader io.Reader
	if body != nil {
		bodyReader = bytes.NewReader(body)
	}

	httpReq, err := http.NewRequestWithContext(ctx, method, upstreamURL, bodyReader)
	if err != nil {
		return nil, 0, nil, requestBuildError("vector stores", p.baseURL)
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if credential := p.credential(ctx); credential != "" {
		httpReq.Header.Set("Authorization", "Bearer "+credential)
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("vector stores request timed out")
		}
		return nil, 0, nil, models.ErrUpstreamProvider(0, "vector stores request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024+1)
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "vector stores response")
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, resp.StatusCode, nil, p.parseError(resp.StatusCode, resp.Header.Get("Retry-After"), respBody, p.credential(ctx))
	}

	return respBody, resp.StatusCode, assistantsResponseHeaders(resp.Header), nil
}

// Close releases resources.
func (p *Provider) Close() error {
	p.slots.Close()
	p.httpClient.CloseIdleConnections()
	if p.decisionHTTPClient != p.httpClient {
		p.decisionHTTPClient.CloseIdleConnections()
	}
	return nil
}

func parseProviderErrorWithHeaders(status int, header http.Header, body []byte) *models.APIError {
	e := parseProviderError(status, body)
	if e != nil && header != nil && (status == http.StatusTooManyRequests || status == http.StatusServiceUnavailable) {
		e.RetryAfter = strings.TrimSpace(header.Get("Retry-After"))
	}
	return e
}

func parseProviderError(status int, body []byte, secrets ...string) (result *models.APIError) {
	// HTTP failures can carry paid generation evidence too. Decode only the
	// known fields; never keep the raw error body in billing records.
	defer func() {
		if result != nil {
			result.ProviderRejected = status >= 400 && status <= 599
		}
		var response models.ChatCompletionResponse
		if result != nil && json.Unmarshal(body, &response) == nil {
			result.BillingEvidence = &models.ProviderBillingEvidence{
				Generation: models.GenerationFromResponse(&response), Usage: response.UsageAtTier(),
			}
		}
	}()
	if len(body) > 10*1024*1024 {
		e := models.ErrUpstreamProvider(status, "The provider returned an error whose details are not shown.")
		e.ProviderStatus = status
		return e
	}
	// Try to parse as OpenAI / OpenRouter / Google OpenAI-compat error format
	// (accepting string or numeric code, and array-wrapped Google RPC envelopes).
	type openAIErrorEnvelope struct {
		Error struct {
			Message  string          `json:"message"`
			Type     string          `json:"type"`
			Code     json.RawMessage `json:"code"`
			Status   string          `json:"status"`
			Param    *string         `json:"param"`
			Metadata json.RawMessage `json:"metadata"`
		} `json:"error"`
	}
	var errResp openAIErrorEnvelope
	parsed, inArray := false, false
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) > 0 && trimmed[0] == '[' {
		var arr []openAIErrorEnvelope
		if err := json.Unmarshal(trimmed, &arr); err == nil && len(arr) > 0 && arr[0].Error.Message != "" {
			errResp = arr[0]
			parsed, inArray = true, true
		}
	} else if err := json.Unmarshal(trimmed, &errResp); err == nil && errResp.Error.Message != "" {
		parsed = true
	}
	if parsed {
		rawCode := strings.TrimSpace(string(errResp.Error.Code))
		var codeStr string
		if rawCode != "" && rawCode != "null" {
			if err := json.Unmarshal(errResp.Error.Code, &codeStr); err != nil {
				var n int64
				if err2 := json.Unmarshal(errResp.Error.Code, &n); err2 == nil {
					codeStr = fmt.Sprintf("%d", n)
				} else {
					codeStr = rawCode
				}
			}
		}
		if errResp.Error.Status != "" && (codeStr == "" || codeStr == fmt.Sprintf("%d", status)) {
			codeStr = errResp.Error.Status
		}
		errType := common.RedactProviderText(errResp.Error.Type, secrets...)
		synthesizedType := false
		if errType == "" {
			switch status {
			case http.StatusUnauthorized:
				errType = models.ErrTypeAuthentication
				synthesizedType = true
			case http.StatusForbidden:
				errType = models.ErrTypePermission
				synthesizedType = true
			}
		}
		errCode := common.RedactProviderText(codeStr, secrets...)
		synthesizedCode := false
		if errCode == "" && status == http.StatusForbidden {
			errCode = "permission_denied"
			synthesizedCode = true
		}
		// Status is what the client gets (an upstream 5xx is a 502);
		// UpstreamStatus keeps the provider's own for the status lists.
		e := &models.APIError{
			Status:           mapProviderStatus(status),
			Type:             errType,
			Code:             errCode,
			SynthesizedType:  synthesizedType,
			SynthesizedCode:  synthesizedCode,
			Message:          withoutFailedGeneration(common.RedactProviderText(errResp.Error.Message, secrets...)),
			UpstreamStatus:   status,
			ProviderStatus:   status,
			ContentModerated: isModerationMetadata(errResp.Error.Metadata),
			FailoverAs502:    inArray,
		}
		if errResp.Error.Param != nil {
			e.ProviderParam = *errResp.Error.Param
		}
		e.RecordRemovedSecrets(errResp.Error.Message, secrets...)
		e.RecordRemovedSecrets(errResp.Error.Type, secrets...)
		e.RecordRemovedSecrets(codeStr, secrets...)
		// A provider may not answer with one of the gateway's own codes.
		models.ReserveGatewayCode(e)
		return e
	}

	// Fallback: use raw body as message.
	// When a non-JSON upstream error body quotes a registered or provider key
	// (raw, escaped, or shortened across the 500-byte cut), withhold the body
	// and answer with the fixed error while keeping the fallback 502 status
	// and upstream status metadata.
	if nonJSONBodyContainsSecret(body, secrets...) {
		e := &models.APIError{
			Status:          http.StatusBadGateway,
			Type:            models.ErrTypeUpstream,
			Code:            fmt.Sprintf("provider_%d", status),
			SynthesizedType: true,
			SynthesizedCode: true,
			Message:         "The provider returned an error whose details are not shown.",
			UpstreamStatus:  status,
			ProviderStatus:  status,
		}
		e.RecordRemovedSecrets(string(body), secrets...)
		return e
	}
	msg := common.ErrorExcerpt(body, common.DefaultErrorExcerptLength, secrets...)
	fallbackMsg := fmt.Sprintf("provider error (HTTP %d): %s", status, msg)
	if msg == "" {
		fallbackMsg = fmt.Sprintf("provider error (HTTP %d)", status)
	}
	e := models.ErrUpstreamProvider(status, fallbackMsg)
	// This fallback read a real HTTP error, not a synthetic gateway failure.
	e.ProviderStatus = status
	if common.IsRefusedRequest(status, body) {
		e.Status, e.Type, e.FailoverAs502 = status, models.ErrTypeInvalidRequest, true
	} else if common.IsRateLimited(status, body) {
		e.Status, e.Type, e.FailoverAs502 = http.StatusTooManyRequests, models.ErrTypeRateLimit, true
	}
	e.RecordRemovedSecrets(string(body), secrets...)
	return e
}

// withoutFailedGeneration drops Groq's pointer to failed_generation, the raw
// model output it sends beside the message. The gateway does not relay that
// field, which no response check has read.
func withoutFailedGeneration(message string) string {
	return strings.TrimSpace(strings.ReplaceAll(message, "See 'failed_generation' for more details.", ""))
}

// streamErrorChunk reports whether a stream chunk is an upstream's error
// object, which an OpenAI-compatible server sends in place of a chunk when it
// fails mid-stream.
func streamErrorChunk(chunk models.StreamChunk) bool {
	raw, ok := chunk.Extra["error"]
	return ok && string(raw) != "null"
}

// resolveModelName returns the model ID as-is. Historically this stripped
// a leading "{prefix}/" routing token, but that's wrong for OpenAI-compatible
// providers like Groq, Together, and Fireworks whose upstream model IDs
// legitimately contain slashes (e.g. "groq/compound-mini",
// "meta-llama/llama-4-scout-17b-16e-instruct", "openai/gpt-oss-120b"). The
// gateway's routing layer resolves the target provider before reaching here,
// so the caller's req.Model is already the upstream-native identifier.
func resolveModelName(model string) string {
	return model
}

func nonJSONBodyContainsSecret(body []byte, secrets ...string) bool {
	if models.ContainsRegisteredValue(body) {
		return true
	}
	for _, secret := range secrets {
		if models.ContainsSecretValue(body, secret) {
			return true
		}
	}
	return false
}

func mapProviderStatus(status int) int {
	switch {
	case status == 429:
		return http.StatusTooManyRequests
	case status >= 500:
		return http.StatusBadGateway
	case status >= 400:
		return status // pass through 4xx
	default:
		return http.StatusBadGateway
	}
}
