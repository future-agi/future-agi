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
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

const (
	defaultAnthropicVersion = "2023-06-01"
	anthropicClaudeCodeBeta = "claude-code-20250219"
	anthropicOAuthBeta      = "oauth-2025-04-20"
)

// Provider implements the Provider interface for the Anthropic Messages API.
type Provider struct {
	id          string
	baseURL     string
	apiKey      string
	oauthBearer bool
	httpClient  *http.Client
	slots       *admission.Limiter
	headers     map[string]string
	minimax     bool
}

// New creates a new Anthropic provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 120 * time.Second
	}

	// max_concurrent, conn_pool_size and queue_timeout come resolved from the
	// registry (local or remote defaults); admission and these defaults cover
	// an instance built from a config that left them unset.
	poolSize := cfg.ConnPoolSize
	if poolSize <= 0 {
		poolSize = admission.DefaultConnPoolSize
	}

	transport := answer.Transport(&http.Transport{
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
	})

	return &Provider{
		id:          id,
		baseURL:     strings.TrimRight(cfg.BaseURL, "/"),
		apiKey:      cfg.APIKey,
		oauthBearer: cfg.OAuthBearer,
		httpClient: &http.Client{
			Transport:     transport,
			Timeout:       timeout,
			CheckRedirect: common.ProviderCheckRedirect(cfg.Headers),
		},
		slots:   admission.New(id, cfg.MaxConcurrent, cfg.QueueTimeout),
		headers: cfg.Headers,
		minimax: cfg.Type == "minimax",
	}, nil
}

func (p *Provider) ID() string { return p.id }

// Address is where the requests go, for what is remembered of it.
func (p *Provider) Address() string { return p.baseURL }

// UpstreamModelName is the id the Messages API translation sends the host
// for model (providers.UpstreamModelNamer). The native pass-through sends
// the body's model as it is.
func (p *Provider) UpstreamModelName(model string) string { return resolveModelName(model) }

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

func (p *Provider) oauthEndpoint(path string) string {
	endpoint := p.endpoint(path)
	if !p.oauthBearer && !strings.HasPrefix(strings.TrimSpace(p.apiKey), "sk-ant-oat") {
		return endpoint
	}
	sep := "?"
	if strings.Contains(endpoint, "?") {
		sep = "&"
	}
	return endpoint + sep + "beta=true"
}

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
// serves the Messages API at addresses and with a credential of its own (Vertex AI). The
// owner of slots closes them.
func (p *Provider) Through(rt http.RoundTripper, slots *admission.Limiter) {
	p.slots.Close()
	p.httpClient.Transport = rt
	p.slots = slots
}

// ChatCompletion sends a non-streaming chat completion request to Anthropic.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	ar, err := p.translateRequest(req)
	if err != nil {
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			return nil, apiErr
		}
		return nil, models.ErrInternal(fmt.Sprintf("anthropic: translating request: %v", err))
	}
	ar.Stream = false

	body, err := json.Marshal(ar)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("anthropic: marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.oauthEndpoint("/v1/messages"), bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("anthropic: creating request: %v", err))
	}

	p.setHeaders(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("anthropic: request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("anthropic: request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()
	models.ObserveUpstreamHeaders(ctx, resp.Header)

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "anthropic: reading response")
	}

	if resp.StatusCode != http.StatusOK {
		apiErr := parseAnthropicError(resp.StatusCode, respBody, p.apiKey)
		if apiErr != nil && (resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusServiceUnavailable) {
			if ra := strings.TrimSpace(resp.Header.Get("Retry-After")); ra != "" {
				apiErr.RetryAfter = ra
			}
		}
		return nil, apiErr
	}

	var ar2 anthropicResponse
	if err := answer.Unmarshal(ctx, respBody, &ar2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("anthropic: parsing response: %v", err))
	}

	return translateResponse(&ar2), nil
}

// StreamChatCompletion sends a streaming chat completion request to Anthropic.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	// Capture routing fields before returning, not after the goroutine waits
	// for admission. Nested payloads remain read-only for the call's lifetime.
	snapshot := *req
	req = &snapshot
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errs)

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- err
			return
		}
		defer p.releaseSemaphore(ctx)

		ar, err := p.translateRequest(req)
		if err != nil {
			var apiErr *models.APIError
			if errors.As(err, &apiErr) {
				errs <- apiErr
				return
			}
			errs <- models.ErrInternal(fmt.Sprintf("anthropic: translating request: %v", err))
			return
		}
		ar.Stream = true

		body, err := json.Marshal(ar)
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("anthropic: marshaling request: %v", err))
			return
		}

		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.oauthEndpoint("/v1/messages"), bytes.NewReader(body))
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("anthropic: creating request: %v", err))
			return
		}

		p.setHeaders(httpReq)
		httpReq.Header.Set("Accept", "text/event-stream")

		resp, err := common.DoStream(p.httpClient, httpReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("anthropic: request timed out")
				return
			}
			errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("anthropic: request failed: %s", common.TransportCause(err)))
			return
		}
		defer resp.Body.Close()
		models.ObserveUpstreamHeaders(ctx, resp.Header)

		if resp.StatusCode != http.StatusOK {
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode,
					fmt.Sprintf("anthropic: error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
				return
			}
			apiErr := parseAnthropicError(resp.StatusCode, respBody, p.apiKey)
			if apiErr != nil && (resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusServiceUnavailable) {
				if ra := strings.TrimSpace(resp.Header.Get("Retry-After")); ra != "" {
					apiErr.RetryAfter = ra
				}
			}
			errs <- apiErr
			return
		}

		models.MarkStreamAccepted(ctx)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), 1024*1024)

		state := newStreamState(p.apiKey)
		var currentEvent string
		var end common.StreamEnd

		for scanner.Scan() {
			line := scanner.Text()
			if line == "" {
				currentEvent = ""
				continue
			}

			if rawEvent, ok := strings.CutPrefix(line, "event:"); ok {
				currentEvent = strings.TrimSpace(rawEvent)
				continue
			}

			rawData, ok := strings.CutPrefix(line, "data:")
			if !ok {
				continue
			}

			data := strings.TrimSpace(rawData)
			if err := answer.Check(data); err != nil {
				errs <- common.ReadError(err, 0, "anthropic: stream read")
				return
			}

			var chunk *models.StreamChunk
			var done bool
			var err error
			answer.EventInTurn(ctx, len(data), func() { chunk, done, err = state.parseSSELine(currentEvent, data) })
			if state.begun {
				models.StreamStarted(ctx)
			}
			if state.active {
				models.StreamActivity(ctx)
			}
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
				end.Sees(chunk)
				select {
				case chunks <- *chunk:
				case <-ctx.Done():
					return
				}
			}

			if done {
				return
			}
			answer.Taken(ctx, chunks, len(data))
		}

		if err := scanner.Err(); err != nil {
			if end.ReadFailed(ctx, err) {
				errs <- common.ReadError(err, 0, "anthropic: stream read")
			}
			return
		}
		if broken := end.Err(ctx); broken != nil {
			errs <- broken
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
func (p *Provider) CreateAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, err
	}
	defer p.releaseSemaphore(ctx)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.oauthEndpoint("/v1/messages"), bytes.NewReader(withToolSchemas(reqBody)))
	if err != nil {
		return nil, 0, nil, models.ErrInternal("anthropic request could not be built")
	}

	p.setNativeHeaders(httpReq, headers)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("anthropic request timed out")
		}
		return nil, 502, nil, models.ErrUpstreamProvider(0, "anthropic request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()
	models.ObserveUpstreamHeaders(ctx, resp.Header)

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "anthropic response")
	}
	if resp.StatusCode >= 400 {
		models.SetRemovedErrorSecrets(ctx, string(respBody), p.apiKey)
		respBody = p.redactNativeErrorBody(ctx, respBody)
	}

	return respBody, resp.StatusCode, resp.Header, nil
}

// CountAnthropicTokens sends a raw Anthropic count_tokens request.
func (p *Provider) CountAnthropicTokens(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, err
	}
	defer p.releaseSemaphore(ctx)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.oauthEndpoint("/v1/messages/count_tokens"), bytes.NewReader(withToolSchemas(reqBody)))
	if err != nil {
		return nil, 0, nil, models.ErrInternal("anthropic count_tokens request could not be built")
	}

	p.setNativeHeaders(httpReq, headers)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("anthropic count_tokens request timed out")
		}
		return nil, 502, nil, models.ErrUpstreamProvider(0, "anthropic count_tokens request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()
	models.ObserveUpstreamHeaders(ctx, resp.Header)

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "anthropic count_tokens response")
	}
	if resp.StatusCode >= 400 {
		models.SetRemovedErrorSecrets(ctx, string(respBody), p.apiKey)
		respBody = p.redactNativeErrorBody(ctx, respBody)
	}

	return respBody, resp.StatusCode, resp.Header, nil
}

// StreamAnthropicMessage sends a streaming native Anthropic Messages API request.
func (p *Provider) StreamAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, err
	}
	// Semaphore released when caller closes the stream.

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.oauthEndpoint("/v1/messages"), bytes.NewReader(withToolSchemas(reqBody)))
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, 0, models.ErrInternal("streaming anthropic request could not be built")
	}

	p.setNativeHeaders(httpReq, headers)

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		p.releaseSemaphore(ctx)
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("streaming anthropic request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, "streaming anthropic request failed: "+common.NativeRelayFailure(err))
	}

	if resp.StatusCode >= 400 {
		defer resp.Body.Close()
		p.releaseSemaphore(ctx)
		models.ObserveUpstreamHeaders(ctx, resp.Header)
		respBody, _ := answer.Read(ctx, resp, 1024*1024)
		return nil, resp.StatusCode, NativeError(resp.StatusCode, resp.Header, respBody, p.apiKey)
	}

	models.ObserveUpstreamHeaders(ctx, resp.Header)
	return &semaphoreReadCloser{ReadCloser: resp.Body, release: func() { p.releaseSemaphore(ctx) }}, resp.StatusCode, nil
}

// redactNativeErrorBody is a native pass-through error body with the
// provider's own key removed exactly first, then the shared credential
// patterns, keeping the body's JSON shape. A key of a shape no pattern knows
// is only caught by the exact match. A large body is left out when the caller has
// left: nobody reads it, and it would wait for a turn.
func (p *Provider) redactNativeErrorBody(ctx context.Context, body []byte) (cleaned []byte) {
	if len(body) > answer.SmallText && errors.Is(ctx.Err(), context.Canceled) {
		return nil
	}
	answer.InTurn(ctx, len(body), func() {
		named := []byte(models.RemoveNamedSecrets(string(body), p.apiKey))
		cleaned = streaming.RedactErrorEvent(streaming.Event{Raw: named}).Raw
	})
	return cleaned
}

// setNativeHeaders sets headers for native Anthropic API requests.
func (p *Provider) setNativeHeaders(req *http.Request, headers map[string]string) {
	req.Header.Set("Content-Type", "application/json")
	if !p.oauthBearer {
		req.Header.Set("x-api-key", p.apiKey)
	}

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
	p.applyOAuthBearerHeaders(req)
}

func (p *Provider) applyOAuthBearerHeaders(req *http.Request) {
	if !p.oauthBearer && !strings.HasPrefix(strings.TrimSpace(p.apiKey), "sk-ant-oat") {
		return
	}
	req.Header.Del("x-api-key")
	req.Header.Set("Authorization", "Bearer "+p.apiKey)
	req.Header.Set("anthropic-beta", mergeOAuthAnthropicBetas(req.Header.Get("anthropic-beta")))
}

// mergeOAuthAnthropicBetas emits the OAuth beta contract in the order expected
// by Claude Code, then preserves any caller betas without duplicates.
func mergeOAuthAnthropicBetas(existing string) string {
	seen := make(map[string]struct{}, 4)
	out := make([]string, 0, 4)
	for _, required := range []string{anthropicClaudeCodeBeta, anthropicOAuthBeta} {
		seen[required] = struct{}{}
		out = append(out, required)
	}
	for _, raw := range strings.Split(existing, ",") {
		tok := strings.TrimSpace(raw)
		if tok == "" {
			continue
		}
		if _, ok := seen[tok]; ok {
			continue
		}
		seen[tok] = struct{}{}
		out = append(out, tok)
	}
	return strings.Join(out, ",")
}

func mergeAnthropicBeta(existing, required string) string {
	parts := strings.Split(existing, ",")
	seen := make(map[string]struct{}, len(parts)+1)
	out := make([]string, 0, len(parts)+1)
	for _, raw := range parts {
		tok := strings.TrimSpace(raw)
		if tok == "" {
			continue
		}
		if _, ok := seen[tok]; ok {
			continue
		}
		seen[tok] = struct{}{}
		out = append(out, tok)
	}
	reqTok := strings.TrimSpace(required)
	if reqTok != "" {
		if _, ok := seen[reqTok]; !ok {
			out = append(out, reqTok)
		}
	}
	return strings.Join(out, ",")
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
	p.slots.Close()
	p.httpClient.CloseIdleConnections()
	return nil
}

func (p *Provider) setHeaders(req *http.Request) {
	req.Header.Set("Content-Type", "application/json")
	if !p.oauthBearer {
		req.Header.Set("x-api-key", p.apiKey)
	}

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
	p.applyOAuthBearerHeaders(req)
}

// OutputLimitVendor implements providers.OutputLimitVendor.
func (p *Provider) OutputLimitVendor() string {
	return common.VendorAt(p.baseURL, "anthropic", "api.anthropic.com")
}

// DocumentsAnswerSchemas implements providers.DocumentsAnswerSchemas:
// https://platform.claude.com/docs/en/build-with-claude/structured-outputs
func (p *Provider) DocumentsAnswerSchemas() bool { return p.OutputLimitVendor() != "" }
