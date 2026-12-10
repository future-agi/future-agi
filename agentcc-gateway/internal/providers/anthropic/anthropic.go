package anthropic

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
)

const defaultAnthropicVersion = "2023-06-01"

// Provider implements the Provider interface for the Anthropic Messages API.
type Provider struct {
	id         string
	baseURL    string
	apiKey     string
	httpClient *http.Client
	semaphore  chan struct{}
	headers    map[string]string

	// vertex: Claude on Vertex AI (rawPredict URLs, Google bearer token, version in body).
	vertex        bool
	tokenProvider *gauth.TokenProvider
}

const vertexAnthropicVersion = "vertex-2023-10-16"

// VertexProvider is Claude on Vertex AI. It wraps Provider without the native
// /v1/messages pass-through, whose URL and body differ on Vertex, so native
// callers reach it through translation instead.
type VertexProvider struct{ p *Provider }

// NewVertex creates a Claude-on-Vertex provider authenticated like the Vertex
// Gemini provider: service_account_json, credentials_file, or (operator config
// on an official Vertex host only) ambient Workload Identity.
func NewVertex(id string, cfg config.ProviderConfig) (*VertexProvider, error) {
	p, err := New(id, cfg)
	if err != nil {
		return nil, err
	}
	p.vertex = true
	ambient := cfg.AllowAmbientGoogleAuth && gauth.VertexEndpoint(p.baseURL)
	if !ambient && cfg.CredentialsFile == "" && cfg.ServiceAccountJSON == "" {
		return &VertexProvider{p}, nil
	}
	var tp *gauth.TokenProvider
	if cfg.ServiceAccountJSON != "" {
		tp, err = gauth.NewTokenProviderJSON([]byte(cfg.ServiceAccountJSON), gauth.ScopeCloudPlatform)
	} else {
		tp, err = gauth.NewTokenProvider(cfg.CredentialsFile, gauth.ScopeCloudPlatform)
	}
	if err != nil {
		if cfg.CredentialsFile == "" && cfg.ServiceAccountJSON == "" {
			slog.Warn("Vertex ambient credentials unavailable; provider starting without a bearer token", "provider", id)
			return &VertexProvider{p}, nil
		}
		return nil, fmt.Errorf("vertex_anthropic: vertex ai credentials: %w", err)
	}
	p.tokenProvider = tp
	return &VertexProvider{p}, nil
}

func (v *VertexProvider) ID() string                   { return v.p.ID() }
func (v *VertexProvider) ClientTimeout() time.Duration { return v.p.ClientTimeout() }
func (v *VertexProvider) Close() error                 { return v.p.Close() }
func (v *VertexProvider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	return v.p.ListModels(ctx)
}
func (v *VertexProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return v.p.ChatCompletion(ctx, req)
}
func (v *VertexProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return v.p.StreamChatCompletion(ctx, req)
}

// newChatRequest builds the upstream request for a translated chat call.
func (p *Provider) newChatRequest(ctx context.Context, ar *anthropicRequest) (*http.Request, error) {
	target := p.endpoint("/v1/messages")
	if p.vertex {
		action := "rawPredict"
		if ar.Stream {
			action = "streamRawPredict"
		}
		target = fmt.Sprintf("%s/publishers/anthropic/models/%s:%s", p.baseURL, url.PathEscape(ar.Model), action)
		ar.Model = ""
		ar.AnthropicVersion = vertexAnthropicVersion
		for k, beta := range p.headers {
			if !strings.EqualFold(k, "anthropic-beta") || beta == "" {
				continue
			}
			for _, b := range strings.Split(beta, ",") {
				ar.AnthropicBeta = append(ar.AnthropicBeta, strings.TrimSpace(b))
			}
		}
	}
	body, err := json.Marshal(ar)
	if err != nil {
		return nil, fmt.Errorf("marshaling request: %w", err)
	}
	httpReq, err := http.NewRequestWithContext(ctx, "POST", target, bytes.NewReader(body))
	if err != nil {
		return nil, fmt.Errorf("creating request: %w", err)
	}
	p.setHeaders(httpReq)
	return httpReq, nil
}

// do sends req. On Vertex a 401 discards the rejected Google token and the
// request is retried once with a fresh one.
func (p *Provider) do(req *http.Request) (*http.Response, error) {
	resp, err := p.httpClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusUnauthorized || p.tokenProvider == nil {
		return resp, err
	}
	p.tokenProvider.Invalidate(strings.TrimPrefix(req.Header.Get("Authorization"), "Bearer "))
	resp.Body.Close()
	retry := req.Clone(req.Context())
	if retry.Body, err = req.GetBody(); err != nil {
		return nil, err
	}
	p.setBearer(retry)
	return p.httpClient.Do(retry)
}

func (p *Provider) setBearer(req *http.Request) {
	req.Header.Del("Authorization")
	if p.tokenProvider != nil {
		if tok := p.tokenProvider.Token(); tok != "" {
			req.Header.Set("Authorization", "Bearer "+tok)
		}
	}
}

// New creates a new Anthropic provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 120 * time.Second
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
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
	}

	return &Provider{
		id:      id,
		baseURL: strings.TrimRight(cfg.BaseURL, "/"),
		apiKey:  cfg.APIKey,
		httpClient: &http.Client{
			Transport: transport,
			Timeout:   timeout,
		},
		semaphore: make(chan struct{}, maxConcurrent),
		headers:   cfg.Headers,
	}, nil
}

func (p *Provider) ID() string { return p.id }

// ClientTimeout reports the timeout on this provider's HTTP client. It bounds
// the whole exchange, a streamed body included, so it is a hard ceiling on any
// request this provider serves.
func (p *Provider) ClientTimeout() time.Duration { return p.httpClient.Timeout }

// endpoint builds an upstream URL for a versioned path such as
// "/v1/messages". Anthropic has no configurable API path prefix, so this
// uses the fixed default rather than cfg.EffectiveAPIPathPrefix() -- the
// model-discovery call for this provider resolves against the same fixed
// prefix, and the two layers must agree on one URL.
func (p *Provider) endpoint(path string) string {
	return config.JoinEndpoint(p.baseURL, config.DefaultAPIPathPrefix, path)
}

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

// ChatCompletion sends a non-streaming chat completion request to Anthropic.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("anthropic: concurrency limit reached")
	}
	defer p.releaseSemaphore()

	ar, err := translateRequest(req)
	if err != nil {
		if apiErr, ok := err.(*models.APIError); ok {
			return nil, apiErr
		}
		return nil, models.ErrInternal(fmt.Sprintf("anthropic: translating request: %v", err))
	}
	ar.Stream = false

	httpReq, err := p.newChatRequest(ctx, ar)
	if err != nil {
		return nil, models.ErrInternal("anthropic: " + err.Error())
	}

	resp, err := p.do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("anthropic: request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("anthropic: request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "anthropic: reading response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, parseAnthropicError(resp.StatusCode, respBody)
	}

	var ar2 anthropicResponse
	if err := json.Unmarshal(respBody, &ar2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("anthropic: parsing response: %v", err))
	}

	return translateResponse(&ar2), nil
}

// StreamChatCompletion sends a streaming chat completion request to Anthropic.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errs)

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- models.ErrGatewayTimeout("anthropic: concurrency limit reached")
			return
		}
		defer p.releaseSemaphore()

		ar, err := translateRequest(req)
		if err != nil {
			if apiErr, ok := err.(*models.APIError); ok {
				errs <- apiErr
				return
			}
			errs <- models.ErrInternal(fmt.Sprintf("anthropic: translating request: %v", err))
			return
		}
		ar.Stream = true

		httpReq, err := p.newChatRequest(ctx, ar)
		if err != nil {
			errs <- models.ErrInternal("anthropic: " + err.Error())
			return
		}
		httpReq.Header.Set("Accept", "text/event-stream")

		resp, err := p.do(httpReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("anthropic: request timed out")
				return
			}
			errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("anthropic: request failed: %v", err))
			return
		}
		defer resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode,
					fmt.Sprintf("anthropic: error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
				return
			}
			errs <- parseAnthropicError(resp.StatusCode, respBody)
			return
		}

		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)

		state := newStreamState()
		var currentEvent string

		for scanner.Scan() {
			line := scanner.Text()

			if strings.HasPrefix(line, "event: ") {
				currentEvent = strings.TrimPrefix(line, "event: ")
				continue
			}

			if !strings.HasPrefix(line, "data: ") {
				continue
			}

			data := strings.TrimPrefix(line, "data: ")
			_ = currentEvent // Event type is also embedded in the JSON data.

			chunk, done, err := state.parseSSELine(currentEvent, data)
			if err != nil {
				var apiErr *models.APIError
				if errors.As(err, &apiErr) {
					errs <- apiErr
					return
				}
				slog.Warn("anthropic: error parsing stream event",
					models.ErrorTypeAttr(err),
					"provider", p.id,
				)
				continue
			}

			if chunk != nil {
				select {
				case chunks <- *chunk:
				case <-ctx.Done():
					return
				}
			}

			if done {
				return
			}
		}

		if err := scanner.Err(); err != nil {
			if ctx.Err() == nil {
				errs <- common.ReadError(err, 0, "anthropic: stream read")
			}
		}
	}()

	return chunks, errs
}

// ListModels returns available models. Anthropic doesn't have a list models endpoint,
// so we return an empty list. Models are configured via the provider config.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	return nil, nil
}

// CreateAnthropicMessage sends a raw Anthropic Messages API request (native pass-through).
func (p *Provider) CreateAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/messages"), bytes.NewReader(reqBody))
	if err != nil {
		return nil, 0, models.ErrInternal(fmt.Sprintf("creating anthropic native request: %v", err))
	}

	p.setNativeHeaders(httpReq, headers)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("anthropic request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, fmt.Sprintf("anthropic request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading anthropic response")
	}

	return respBody, resp.StatusCode, nil
}

// CountAnthropicTokens sends a raw Anthropic count_tokens request.
func (p *Provider) CountAnthropicTokens(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	defer p.releaseSemaphore()

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/messages/count_tokens"), bytes.NewReader(reqBody))
	if err != nil {
		return nil, 0, models.ErrInternal(fmt.Sprintf("creating anthropic count_tokens request: %v", err))
	}

	p.setNativeHeaders(httpReq, headers)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("anthropic count_tokens request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, fmt.Sprintf("anthropic count_tokens request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading anthropic count_tokens response")
	}

	return respBody, resp.StatusCode, nil
}

// StreamAnthropicMessage sends a streaming native Anthropic Messages API request.
func (p *Provider) StreamAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("provider concurrency limit reached")
	}
	// Semaphore released when caller closes the stream.

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.endpoint("/v1/messages"), bytes.NewReader(reqBody))
	if err != nil {
		p.releaseSemaphore()
		return nil, 0, models.ErrInternal(fmt.Sprintf("creating streaming anthropic request: %v", err))
	}

	p.setNativeHeaders(httpReq, headers)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		p.releaseSemaphore()
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("streaming anthropic request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, fmt.Sprintf("streaming anthropic request failed: %v", err))
	}

	if resp.StatusCode >= 400 {
		defer resp.Body.Close()
		p.releaseSemaphore()
		respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		return nil, resp.StatusCode, models.ErrUpstreamProvider(resp.StatusCode, string(respBody))
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, resp.StatusCode, nil
}

// setNativeHeaders sets headers for native Anthropic API requests.
func (p *Provider) setNativeHeaders(req *http.Request, headers map[string]string) {
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-api-key", p.apiKey)

	// Set default version if not overridden.
	version := defaultAnthropicVersion
	if v, ok := headers["anthropic-version"]; ok && v != "" {
		version = v
	}
	req.Header.Set("anthropic-version", version)

	// Forward other Anthropic-specific headers.
	for k, v := range headers {
		if k != "anthropic-version" { // already set above
			req.Header.Set(k, v)
		}
	}

	// Apply provider config headers.
	for k, v := range p.headers {
		if req.Header.Get(k) == "" {
			req.Header.Set(k, v)
		}
	}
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

// Close releases resources.
func (p *Provider) Close() error {
	p.httpClient.CloseIdleConnections()
	return nil
}

func (p *Provider) setHeaders(req *http.Request) {
	req.Header.Set("Content-Type", "application/json")
	if p.vertex {
		p.setBearer(req)
		for k, v := range p.headers {
			// Version and betas travel in the body; never forward an Anthropic key to Google.
			if !strings.EqualFold(k, "anthropic-version") && !strings.EqualFold(k, "anthropic-beta") && !strings.EqualFold(k, "x-api-key") {
				req.Header.Set(k, v)
			}
		}
		return
	}
	req.Header.Set("x-api-key", p.apiKey)

	// Set anthropic-version from config headers or use default.
	version := defaultAnthropicVersion
	if v, ok := p.headers["anthropic-version"]; ok {
		version = v
	}
	req.Header.Set("anthropic-version", version)

	// Apply any additional headers from config.
	for k, v := range p.headers {
		if k == "anthropic-version" {
			continue // Already set above.
		}
		req.Header.Set(k, v)
	}
}
