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
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// Provider implements the Provider interface for OpenAI-compatible APIs.
type Provider struct {
	id                 string
	baseURL            string
	pathPrefix         string
	apiKey             string
	httpClient         *http.Client
	decisionHTTPClient *http.Client
	semaphore          chan struct{}
	// openAIAPI reports whether baseURL points at the official OpenAI API, whose
	// max_tokens/max_completion_tokens handling differs from other OpenAI-format
	// upstreams. See normalizeMaxTokens.
	openAIAPI bool
	// configType is the provider config's type ("deepinfra", "openrouter", …),
	// "" when the config sets none.
	configType string
	// baseURLHost is base_url's hostname, lower-cased, without a trailing dot.
	baseURLHost string
	// ignoreProviderCost is the config's ignore_provider_cost.
	ignoreProviderCost bool
}

// officialAPIHost is the host of the official OpenAI API. Other upstreams speak
// the same wire format but not the same parameter contract.
const officialAPIHost = "api.openai.com"

// isOfficialAPI reports whether baseURL points at the official OpenAI API.
func isOfficialAPI(baseURL string) bool {
	u, err := url.Parse(baseURL)
	if err != nil {
		return false
	}
	return strings.EqualFold(u.Hostname(), officialAPIHost)
}

// New creates a new OpenAI-compatible provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 60 * time.Second
	}

	maxConcurrent := cfg.MaxConcurrent
	if maxConcurrent == 0 {
		maxConcurrent = 100
	}

	poolSize := cfg.ConnPoolSize
	if poolSize == 0 {
		poolSize = 100
	}

	transport := &http.Transport{
		MaxIdleConns:        max(poolSize*2, 200),
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
		Proxy:               cfg.Proxy,
	}
	if cfg.SkipTLS {
		transport.TLSClientConfig = &tls.Config{InsecureSkipVerify: true} //nolint:gosec // user-opted skip
		slog.Warn("TLS verification disabled for provider", "provider", id)
	}

	client := &http.Client{Transport: transport, Timeout: timeout}
	decisionClient := client
	if cfg.DecisionProxy != nil || cfg.DecisionDialContext != nil {
		decisionTransport := transport.Clone()
		if cfg.DecisionProxy != nil {
			decisionTransport.Proxy = cfg.DecisionProxy
		}
		if cfg.DecisionDialContext != nil {
			decisionTransport.DialContext = cfg.DecisionDialContext
		}
		decisionClient = &http.Client{Transport: decisionTransport, Timeout: timeout}
	}

	return &Provider{
		id:                 id,
		baseURL:            strings.TrimRight(cfg.BaseURL, "/"),
		pathPrefix:         cfg.EffectiveAPIPathPrefix(),
		apiKey:             cfg.APIKey,
		httpClient:         client,
		decisionHTTPClient: decisionClient,
		semaphore:          make(chan struct{}, maxConcurrent),
		openAIAPI:          isOfficialAPI(cfg.BaseURL),
		configType:         cfg.Type,
		baseURLHost:        hostname(cfg.BaseURL),
		ignoreProviderCost: cfg.IgnoreProviderCost,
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

// ConfiguredType is the type the provider's config records, or "".
func (p *Provider) ConfiguredType() string { return p.configType }

// BaseURLHost is the hostname of the provider's base_url, lower-cased.
func (p *Provider) BaseURLHost() string { return p.baseURLHost }

// IgnoresProviderCost reports the config's ignore_provider_cost.
func (p *Provider) IgnoresProviderCost() bool { return p.ignoreProviderCost }

// ClientTimeout reports the timeout on this provider's HTTP client. It bounds
// the whole exchange, a streamed body included, so it is a hard ceiling on any
// request this provider serves.
func (p *Provider) ClientTimeout() time.Duration { return p.httpClient.Timeout }

func (p *Provider) acquireSemaphore(ctx context.Context) error {
	select {
	case p.semaphore <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (p *Provider) releaseSemaphore() {
	<-p.semaphore
}

// OCR forwards a /v1/ocr request to the provider's upstream. Used for
// Mistral (which serves POST https://api.mistral.ai/v1/ocr) when aliased to
// the openai-compat provider via the mistral preset. Returns the response
// body parsed into the shared OCRResponse shape.
func (p *Provider) OCR(ctx context.Context, req *models.OCRRequest) (*models.OCRResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	body, err := json.Marshal(req)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	buildReq := func() (*http.Request, error) {
		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/ocr"), bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		httpReq.Header.Set("Content-Type", "application/json")
		if p.apiKey != "" {
			httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
		}
		return httpReq, nil
	}

	resp, err := p.doWithConnRetry(ctx, buildReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 25*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, parseProviderErrorWithHeaders(resp.StatusCode, resp.Header, respBody)
	}

	var out models.OCRResponse
	if err := json.Unmarshal(respBody, &out); err != nil {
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
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	reqCopy := *req
	reqCopy.Stream = false

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	buildReq := func() (*http.Request, error) {
		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/completions"), bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		httpReq.Header.Set("Content-Type", "application/json")
		if p.apiKey != "" {
			httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
		}
		return httpReq, nil
	}

	resp, err := p.doWithConnRetry(ctx, buildReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, parseProviderErrorWithHeaders(resp.StatusCode, resp.Header, respBody)
	}

	var result models.CompletionResponse
	if err := json.Unmarshal(respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing provider response: %v", err))
	}
	return &result, nil
}

// ChatCompletion sends a non-streaming chat completion request.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	// Decided here, so every caller gets it: the chat handlers, failover and
	// model fallbacks, async jobs, scheduled completions, batches, the traffic
	// mirror and the routes that translate their own dialect into a chat
	// request. See ChatNeedsResponses and UnsupportedChatRoute.
	if apiErr := p.UnsupportedChatRoute(req); apiErr != nil {
		return nil, apiErr
	}
	if p.ChatNeedsResponses(req) {
		return p.ChatCompletionViaResponses(ctx, req)
	}
	prepared, policyErr := common.PrepareDirectToolPolicy(req, common.ToolPolicySupport{Provider: "openai", ParallelCalls: true, RequiredChoice: true, NamedChoice: true, NoneChoice: true})
	if policyErr != nil {
		return nil, policyErr
	}
	req = prepared

	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	// Strip provider prefix from model name.
	actualModel := resolveModelName(req.Model)

	// Create a copy with the resolved model name.
	reqCopy := *req
	reqCopy.Model = actualModel
	reqCopy.Stream = false
	p.normalizeMaxTokens(&reqCopy)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	buildReq := func() (*http.Request, error) {
		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/chat/completions"), bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		httpReq.Header.Set("Content-Type", "application/json")
		if p.apiKey != "" {
			httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
		}
		return httpReq, nil
	}

	resp, err := p.doWithConnRetry(ctx, buildReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024)) // 10MB limit
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.chatProviderErrorWithHeaders(actualModel, resp.StatusCode, resp.Header, respBody)
	}

	var result models.ChatCompletionResponse
	if err := json.Unmarshal(respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing provider response: %v", err))
	}

	return &result, nil
}

// StreamChatCompletion sends a streaming chat completion request.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	// As in ChatCompletion: every streaming caller gets the Responses route,
	// and a model this upstream serves only there is refused.
	if apiErr := p.UnsupportedChatRoute(req); apiErr != nil {
		chunks := make(chan models.StreamChunk)
		errs := make(chan error, 1)
		close(chunks)
		errs <- apiErr
		close(errs)
		return chunks, errs
	}
	if p.ChatNeedsResponses(req) {
		return p.StreamChatCompletionViaResponses(ctx, req)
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
			errs <- models.ErrGatewayTimeout("provider concurrency limit reached")
			return
		}
		defer p.releaseSemaphore()

		actualModel := resolveModelName(req.Model)
		reqCopy := *req
		reqCopy.Model = actualModel
		reqCopy.Stream = true
		// An OpenAI-format stream reports usage only when asked. Asked here,
		// every route that streams through this provider can be priced, not
		// only the one that remembered to set it.
		reqCopy.StreamOptions = &models.StreamOptions{IncludeUsage: true}
		p.normalizeMaxTokens(&reqCopy)

		body, err := json.Marshal(&reqCopy)
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
			return
		}

		buildReq := func() (*http.Request, error) {
			httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/chat/completions"), bytes.NewReader(body))
			if err != nil {
				return nil, err
			}
			httpReq.Header.Set("Content-Type", "application/json")
			httpReq.Header.Set("Accept", "text/event-stream")
			if p.apiKey != "" {
				httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
			}
			return httpReq, nil
		}

		resp, err := p.doWithConnRetry(ctx, buildReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("provider request timed out")
				return
			}
			errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %v", err))
			return
		}
		defer resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode,
					fmt.Sprintf("provider error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
				return
			}
			errs <- p.chatProviderErrorWithHeaders(actualModel, resp.StatusCode, resp.Header, respBody)
			return
		}

		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)

		for scanner.Scan() {
			line := scanner.Text()

			if line == "" {
				continue
			}

			if !strings.HasPrefix(line, "data: ") {
				continue
			}

			data := strings.TrimPrefix(line, "data: ")

			if data == "[DONE]" {
				return
			}

			var chunk models.StreamChunk
			if err := json.Unmarshal([]byte(data), &chunk); err != nil {
				slog.Warn("failed to parse stream chunk",
					models.ErrorTypeAttr(err),
					"provider", p.id,
				)
				continue
			}
			if streamErrorChunk(chunk) {
				// The upstream failed mid-stream. Relayed as a chunk, the
				// error reached the client but the stream ended as a success.
				errs <- parseProviderError(http.StatusBadGateway, []byte(data))
				return
			}

			select {
			case chunks <- chunk:
			case <-ctx.Done():
				return
			}
		}

		if err := scanner.Err(); err != nil {
			if ctx.Err() == nil {
				errs <- common.ReadError(err, 0, "stream read")
			}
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

	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("list models returned status %d", resp.StatusCode)
	}

	var result models.ModelListResponse
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, err
	}

	return result.Data, nil
}

// CreateImage sends an image generation request (DALL-E).
func (p *Provider) CreateImage(ctx context.Context, req *models.ImageRequest) (*models.ImageResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	reqCopy := *req
	reqCopy.Model = resolveModelName(req.Model)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling image request: %v", err))
	}

	buildReq := func() (*http.Request, error) {
		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/images/generations"), bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		httpReq.Header.Set("Content-Type", "application/json")
		if p.apiKey != "" {
			httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
		}
		return httpReq, nil
	}

	resp, err := p.doWithConnRetry(ctx, buildReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("image request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("image request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading image response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, parseProviderErrorWithHeaders(resp.StatusCode, resp.Header, respBody)
	}

	var result models.ImageResponse
	if err := json.Unmarshal(respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing image response: %v", err))
	}

	return &result, nil
}

// CreateSpeech sends a text-to-speech request and returns an audio stream.
func (p *Provider) CreateSpeech(ctx context.Context, req *models.SpeechRequest) (io.ReadCloser, string, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, "", models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	// NOTE: semaphore is released when the caller closes the returned ReadCloser.

	reqCopy := *req
	reqCopy.Model = resolveModelName(req.Model)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		p.releaseSemaphore()
		return nil, "", models.ErrInternal(fmt.Sprintf("marshaling speech request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/audio/speech"), bytes.NewReader(body))
	if err != nil {
		p.releaseSemaphore()
		return nil, "", models.ErrInternal(fmt.Sprintf("creating speech request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		p.releaseSemaphore()
		if common.TimedOut(ctx, err) {
			return nil, "", models.ErrGatewayTimeout("speech request timed out")
		}
		return nil, "", models.ErrUpstreamProvider(0, fmt.Sprintf("speech request failed: %v", err))
	}

	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		p.releaseSemaphore()
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if readErr != nil {
			return nil, "", models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("speech error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return nil, "", parseProviderError(resp.StatusCode, respBody)
	}

	contentType := resp.Header.Get("Content-Type")
	if contentType == "" {
		contentType = "audio/mpeg"
	}

	// Wrap the body to release semaphore on close.
	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, contentType, nil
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
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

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
		return nil, models.ErrInternal(fmt.Sprintf("creating multipart file: %v", err))
	}
	if _, err := filePart.Write(req.FileData); err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("writing file data: %v", err))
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

	if err := writer.Close(); err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("closing multipart writer: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/audio/transcriptions"), &buf)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating transcription request: %v", err))
	}

	httpReq.Header.Set("Content-Type", writer.FormDataContentType())
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("transcription request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("transcription request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading transcription response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, parseProviderError(resp.StatusCode, respBody)
	}

	result, err := models.NewTranscriptionResponse(respBody, resp.Header.Get("Content-Type"))
	if err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing transcription response: %v", err))
	}
	return result, nil
}

// CreateResponse sends a Responses API request and returns the raw JSON response.
func (p *Provider) CreateResponse(ctx context.Context, reqBody []byte) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/responses"), bytes.NewReader(reqBody))
	if err != nil {
		return nil, 0, models.ErrInternal(fmt.Sprintf("creating responses request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("responses request timed out")
		}
		return nil, 0, models.ErrUpstreamProvider(0, fmt.Sprintf("responses request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading responses body")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, parseProviderError(resp.StatusCode, respBody)
	}

	return respBody, resp.StatusCode, nil
}

// StreamResponse sends a streaming Responses API request and returns the SSE stream.
func (p *Provider) StreamResponse(ctx context.Context, reqBody []byte) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	// NOTE: semaphore is released when the caller closes the returned ReadCloser.

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/responses"), bytes.NewReader(reqBody))
	if err != nil {
		p.releaseSemaphore()
		return nil, 0, models.ErrInternal(fmt.Sprintf("creating streaming responses request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		p.releaseSemaphore()
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("streaming responses request timed out")
		}
		return nil, 0, models.ErrUpstreamProvider(0, fmt.Sprintf("streaming responses request failed: %v", err))
	}

	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		p.releaseSemaphore()
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if readErr != nil {
			return nil, resp.StatusCode, models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("responses error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return nil, resp.StatusCode, parseProviderError(resp.StatusCode, respBody)
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, resp.StatusCode, nil
}

// CreateTranslation sends an audio translation request (Whisper — translates to English).
func (p *Provider) CreateTranslation(ctx context.Context, req *models.TranslationRequest) (*models.TranslationResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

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
		return nil, models.ErrInternal(fmt.Sprintf("creating multipart file: %v", err))
	}
	if _, err := filePart.Write(req.FileData); err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("writing file data: %v", err))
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
		return nil, models.ErrInternal(fmt.Sprintf("closing multipart writer: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/audio/translations"), &buf)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating translation request: %v", err))
	}

	httpReq.Header.Set("Content-Type", writer.FormDataContentType())
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("translation request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("translation request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading translation response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, parseProviderError(resp.StatusCode, respBody)
	}

	result, err := models.NewTranscriptionResponse(respBody, resp.Header.Get("Content-Type"))
	if err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing translation response: %v", err))
	}
	return result, nil
}

// CreateEmbedding sends an embedding request.
func (p *Provider) CreateEmbedding(ctx context.Context, req *models.EmbeddingRequest) (*models.EmbeddingResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	reqCopy := *req
	reqCopy.Model = resolveModelName(req.Model)

	body, err := json.Marshal(&reqCopy)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling embedding request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/embeddings"), bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating embedding request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("embedding request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("embedding request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading embedding response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, parseProviderError(resp.StatusCode, respBody)
	}

	var result models.EmbeddingResponse
	if err := json.Unmarshal(respBody, &result); err != nil {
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

// ProxyAssistantsRequest forwards a non-streaming Assistants API request to OpenAI.
func (p *Provider) ProxyAssistantsRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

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
		return nil, 0, nil, models.ErrInternal("assistants request could not be built")
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("OpenAI-Beta", "assistants=v2")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("assistants request timed out")
		}
		return nil, 0, nil, models.ErrUpstreamProvider(0, "assistants request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "assistants response")
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, resp.StatusCode, nil, parseProviderError(resp.StatusCode, respBody)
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
		return nil, 0, nil, models.ErrGatewayTimeout("provider concurrency limit reached")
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
		p.releaseSemaphore()
		return nil, 0, nil, models.ErrInternal("streaming assistants request could not be built")
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	httpReq.Header.Set("OpenAI-Beta", "assistants=v2")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		p.releaseSemaphore()
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("streaming assistants request timed out")
		}
		return nil, 0, nil, models.ErrUpstreamProvider(0, "streaming assistants request failed: "+common.NativeRelayFailure(err))
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		defer resp.Body.Close()
		p.releaseSemaphore()
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if readErr != nil {
			return nil, resp.StatusCode, nil, models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("assistants error (HTTP %d), failed to read body: %s", resp.StatusCode, common.RelayReadFailure(readErr)))
		}
		return nil, resp.StatusCode, nil, parseProviderError(resp.StatusCode, respBody)
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, resp.StatusCode, assistantsResponseHeaders(resp.Header), nil
}

// ProxyVectorStoresRequest forwards a Vector Stores API request (no OpenAI-Beta header).
func (p *Provider) ProxyVectorStoresRequest(ctx context.Context, method string, path string, body []byte, queryParams url.Values) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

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
		return nil, 0, nil, models.ErrInternal("vector stores request could not be built")
	}

	httpReq.Header.Set("Content-Type", "application/json")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("vector stores request timed out")
		}
		return nil, 0, nil, models.ErrUpstreamProvider(0, "vector stores request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "vector stores response")
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, resp.StatusCode, nil, parseProviderError(resp.StatusCode, respBody)
	}

	return respBody, resp.StatusCode, assistantsResponseHeaders(resp.Header), nil
}

// Close releases resources.
func (p *Provider) Close() error {
	p.httpClient.CloseIdleConnections()
	if p.decisionHTTPClient != p.httpClient {
		p.decisionHTTPClient.CloseIdleConnections()
	}
	return nil
}

// doWithConnRetry executes an upstream HTTP request and automatically retries
// once on a fresh connection when a connection-level failure occurs before any
// response bytes arrive (e.g. HTTP/2 GOAWAY, reset, EOF, connection refused),
// even when routing.retry is disabled.
func (p *Provider) doWithConnRetry(ctx context.Context, buildReq func() (*http.Request, error)) (*http.Response, error) {
	req, err := buildReq()
	if err != nil {
		return nil, err
	}
	resp, err := p.httpClient.Do(req)
	if err == nil || ctx.Err() != nil || !isPreResponseTransportError(err) {
		return resp, err
	}

	slog.Warn("retrying upstream request once after pre-response transport error",
		"provider", p.id, "error", err)
	p.httpClient.CloseIdleConnections()

	retryReq, buildErr := buildReq()
	if buildErr != nil {
		return nil, err
	}
	retryReq.Close = true
	return p.httpClient.Do(retryReq)
}

// isPreResponseTransportError reports whether err is a connection-level error
// that arrived before any response headers/bytes were received (such as HTTP/2
// GOAWAY, stream reset, unexpected EOF, or TCP reset/refused) and is safe to
// retry once on a fresh connection.
func isPreResponseTransportError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return false
	}
	if errors.Is(err, io.EOF) ||
		errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, syscall.ECONNRESET) ||
		errors.Is(err, syscall.ECONNREFUSED) ||
		errors.Is(err, syscall.EPIPE) {
		return true
	}
	msg := err.Error()
	return strings.Contains(msg, "GOAWAY") ||
		strings.Contains(msg, "server sent GOAWAY") ||
		strings.Contains(msg, "connection reset by peer") ||
		strings.Contains(msg, "broken pipe") ||
		strings.Contains(msg, "http2: client connection lost") ||
		strings.Contains(msg, "http2: server closed idle connection")
}

func parseProviderError(status int, body []byte) *models.APIError {
	return parseProviderErrorWithHeaders(status, nil, body)
}

// providerErrorEnvelope tolerates OpenRouter and other OpenAI-compatible
// upstreams that emit numeric error.code values (e.g. "code": 400 or 429) as
// well as string codes.
type providerErrorEnvelope struct {
	Error struct {
		Message string          `json:"message"`
		Type    string          `json:"type"`
		Code    json.RawMessage `json:"code"`
		Param   *string         `json:"param"`
	} `json:"error"`
}

func decodeErrorCode(raw json.RawMessage) string {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		return ""
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return s
	}
	var n int64
	if err := json.Unmarshal(raw, &n); err == nil {
		return strconv.FormatInt(n, 10)
	}
	return trimmed
}

func parseProviderErrorWithHeaders(status int, header http.Header, body []byte) *models.APIError {
	mappedStatus := mapProviderStatus(status)
	var retryAfter string
	if header != nil && (status == http.StatusTooManyRequests || status == http.StatusServiceUnavailable) {
		retryAfter = strings.TrimSpace(header.Get("Retry-After"))
	}

	// Try to parse as OpenAI / OpenRouter error format (accepting string or numeric code).
	var env providerErrorEnvelope
	if err := json.Unmarshal(body, &env); err == nil && env.Error.Message != "" {
		errType := env.Error.Type
		errCode := decodeErrorCode(env.Error.Code)
		if errType == "" {
			errType = defaultErrorTypeForStatus(mappedStatus)
		}
		if errCode == "" {
			errCode = defaultErrorCodeForStatus(mappedStatus, status)
		}
		return &models.APIError{
			Status:         mappedStatus,
			Type:           errType,
			Code:           errCode,
			Param:          env.Error.Param,
			Message:        env.Error.Message,
			RetryAfter:     retryAfter,
			UpstreamStatus: status,
		}
	}

	// Fallback: use raw body as message, preserving 400/422 and 429 statuses.
	msg := strings.TrimSpace(string(body))
	if len(msg) > 500 {
		msg = msg[:500] + "..."
	}
	if status == http.StatusBadRequest || status == http.StatusUnprocessableEntity || status == http.StatusTooManyRequests {
		if msg == "" {
			msg = fmt.Sprintf("provider error (HTTP %d)", status)
		}
		return &models.APIError{
			Status:         mappedStatus,
			Type:           defaultErrorTypeForStatus(mappedStatus),
			Code:           defaultErrorCodeForStatus(mappedStatus, status),
			Message:        msg,
			RetryAfter:     retryAfter,
			UpstreamStatus: status,
		}
	}
	apiErr := models.ErrUpstreamProvider(status, fmt.Sprintf("provider error (HTTP %d): %s", status, msg))
	apiErr.RetryAfter = retryAfter
	apiErr.UpstreamStatus = status
	return apiErr
}

func defaultErrorTypeForStatus(mappedStatus int) string {
	switch mappedStatus {
	case http.StatusTooManyRequests:
		return models.ErrTypeRateLimit
	case http.StatusUnauthorized:
		return models.ErrTypeAuthentication
	case http.StatusForbidden:
		return models.ErrTypePermission
	case http.StatusBadRequest, http.StatusUnprocessableEntity, http.StatusNotFound:
		return models.ErrTypeInvalidRequest
	default:
		return models.ErrTypeUpstream
	}
}

func defaultErrorCodeForStatus(mappedStatus, upstreamStatus int) string {
	switch mappedStatus {
	case http.StatusTooManyRequests:
		return "rate_limit_exceeded"
	case http.StatusForbidden:
		return "permission_denied"
	case http.StatusBadRequest:
		return "invalid_request"
	default:
		return fmt.Sprintf("provider_%d", upstreamStatus)
	}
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

func mapProviderStatus(status int) int {
	switch {
	case status == http.StatusTooManyRequests:
		return http.StatusTooManyRequests
	case status == http.StatusUnprocessableEntity:
		return http.StatusBadRequest
	case status >= 500:
		return http.StatusBadGateway
	case status >= 400:
		return status // pass through 4xx (including 400)
	default:
		return http.StatusBadGateway
	}
}
