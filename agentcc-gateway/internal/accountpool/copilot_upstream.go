package accountpool

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

const (
	// DefaultGitHubCopilotTokenURL exchanges a GitHub OAuth token for a short-lived Copilot API token.
	DefaultGitHubCopilotTokenURL = "https://api.github.com/copilot_internal/v2/token"
	// DefaultGitHubCopilotBaseURL is the fallback Copilot chat completions API base URL.
	DefaultGitHubCopilotBaseURL = "https://api.githubcopilot.com"
	// DefaultGitHubModelsBaseURL is the fallback GitHub Models inference API base URL.
	DefaultGitHubModelsBaseURL = "https://models.inference.ai.azure.com"

	copilotEditorVersion       = "vscode/1.99.0"
	copilotEditorPluginVersion = "copilot-chat/0.26.7"
	copilotIntegrationID       = "vscode-chat"
	copilotUserAgent           = "GitHubCopilotChat/0.26.7"
	copilotTokenRefreshBuffer  = 60 * time.Second
	copilotModelsFallbackTTL   = 5 * time.Minute
)

type copilotTokenEntry struct {
	token     string
	apiBase   string
	expiresAt time.Time
}

type copilotTokenCall struct {
	done              chan struct{}
	entry             copilotTokenEntry
	useModelsFallback bool
	err               error
}

type copilotTokenResponse struct {
	Token     string `json:"token"`
	ExpiresAt int64  `json:"expires_at"`
	Endpoints struct {
		API string `json:"api"`
	} `json:"endpoints"`
}

// CopilotUpstreamProvider implements providers.Provider for GitHub OAuth accounts.
// It exchanges the stored GitHub OAuth token for a short-lived Copilot API token
// with caching and singleflight deduplication, retrying once on HTTP 401.
// If token exchange returns 403/404 and the account scopes include "models:read",
// it falls back to the GitHub Models inference endpoint.
type CopilotUpstreamProvider struct {
	githubToken   string
	scopes        []string
	tokenURL      string
	chatBaseURL   string
	modelsBaseURL string
	httpClient    *http.Client
	now           func() time.Time

	mu                  sync.Mutex
	cached              copilotTokenEntry
	modelsFallbackUntil time.Time
	inFlight            *copilotTokenCall
}

// NewCopilotUpstreamProvider constructs a CopilotUpstreamProvider backed by githubToken.
// tokenURL and chatBaseURL may be empty (defaulting to official GitHub Copilot endpoints)
// or overridden for deterministic unit tests.
func NewCopilotUpstreamProvider(githubToken string, scopes []string, tokenURL, chatBaseURL string, httpClient *http.Client) *CopilotUpstreamProvider {
	tokURL := strings.TrimSpace(tokenURL)
	if tokURL == "" {
		tokURL = DefaultGitHubCopilotTokenURL
	}
	baseURL := strings.TrimRight(strings.TrimSpace(chatBaseURL), "/")
	if baseURL == "" {
		baseURL = DefaultGitHubCopilotBaseURL
	}
	client := httpClient
	if client == nil {
		client = newSSRFSafeHTTPClient(120 * time.Second)
	}
	return &CopilotUpstreamProvider{
		githubToken:   strings.TrimSpace(githubToken),
		scopes:        append([]string(nil), scopes...),
		tokenURL:      tokURL,
		chatBaseURL:   baseURL,
		modelsBaseURL: DefaultGitHubModelsBaseURL,
		httpClient:    client,
		now:           time.Now,
	}
}

// ID returns the provider identifier.
func (p *CopilotUpstreamProvider) ID() string { return "github-models" }

// Close satisfies providers.Provider.
func (p *CopilotUpstreamProvider) Close() error { return nil }

// ListModels returns the default GitHub Models / Copilot catalog list.
func (p *CopilotUpstreamProvider) ListModels(_ context.Context) ([]models.ModelObject, error) {
	now := p.now().Unix()
	list := DefaultModelsForProvider("github-models")
	out := make([]models.ModelObject, 0, len(list))
	for _, id := range list {
		out = append(out, models.ModelObject{
			ID:      id,
			Object:  "model",
			Created: now,
			OwnedBy: "github-models",
		})
	}
	return out, nil
}

func isAllowedCopilotEndpointURL(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if !isSafeOAuthURL(trimmed) {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if allowInsecureLoopbackForTest.Load() && isLoopbackHostName(host) {
		return true
	}
	return strings.EqualFold(u.Scheme, "https") &&
		(host == "githubcopilot.com" || strings.HasSuffix(host, ".githubcopilot.com"))
}

func (p *CopilotUpstreamProvider) hasModelsReadScope() bool {
	for _, raw := range p.scopes {
		for _, tok := range strings.Fields(raw) {
			if strings.EqualFold(tok, "models:read") {
				return true
			}
		}
	}
	return false
}

func normalizeCopilotModel(model string) string {
	trimmed := strings.TrimSpace(model)
	if prefix, suffix, ok := strings.Cut(trimmed, "/"); ok && suffix != "" {
		switch strings.ToLower(strings.TrimSpace(prefix)) {
		case "github-models", "github", "github_copilot":
			return strings.TrimSpace(suffix)
		}
	}
	return trimmed
}

func drainHTTPBody(r io.Reader) {
	if r == nil {
		return
	}
	if _, err := io.Copy(io.Discard, io.LimitReader(r, 4096)); err != nil {
		return
	}
}

func (p *CopilotUpstreamProvider) invalidateToken(failedToken string) {
	p.mu.Lock()
	if failedToken != "" && p.cached.token == failedToken {
		p.cached = copilotTokenEntry{}
	}
	p.mu.Unlock()
}

func (p *CopilotUpstreamProvider) getCopilotToken(ctx context.Context, forceRefresh bool) (copilotTokenEntry, bool, error) {
	now := p.now()
	p.mu.Lock()
	if !forceRefresh {
		if !p.modelsFallbackUntil.IsZero() && now.Before(p.modelsFallbackUntil) {
			p.mu.Unlock()
			return copilotTokenEntry{}, true, nil
		}
		if p.cached.token != "" && now.Add(copilotTokenRefreshBuffer).Before(p.cached.expiresAt) {
			entry := p.cached
			p.mu.Unlock()
			return entry, false, nil
		}
	}
	if p.inFlight != nil {
		call := p.inFlight
		p.mu.Unlock()
		select {
		case <-call.done:
			return call.entry, call.useModelsFallback, call.err
		case <-ctx.Done():
			return copilotTokenEntry{}, false, ctx.Err()
		}
	}
	call := &copilotTokenCall{done: make(chan struct{})}
	p.inFlight = call
	p.mu.Unlock()

	defer func() {
		p.mu.Lock()
		p.inFlight = nil
		p.mu.Unlock()
		close(call.done)
	}()

	exchangeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
	defer cancel()

	entry, useFallback, err := p.exchangeToken(exchangeCtx)
	call.entry = entry
	call.useModelsFallback = useFallback
	call.err = err

	if err == nil {
		p.mu.Lock()
		if useFallback {
			p.cached = copilotTokenEntry{}
			p.modelsFallbackUntil = p.now().Add(copilotModelsFallbackTTL)
		} else {
			p.cached = entry
			p.modelsFallbackUntil = time.Time{}
		}
		p.mu.Unlock()
	}
	return entry, useFallback, err
}

func (p *CopilotUpstreamProvider) exchangeToken(ctx context.Context) (copilotTokenEntry, bool, error) {
	if !isSafeOAuthURL(p.tokenURL) {
		return copilotTokenEntry{}, false, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "copilot_unsafe_endpoint",
			Message: "GitHub Copilot token exchange endpoint must be a safe HTTPS URL",
		}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.tokenURL, nil)
	if err != nil {
		return copilotTokenEntry{}, false, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "copilot_token_exchange_failed",
			Message: "Failed to build GitHub Copilot token exchange request",
		}
	}
	req.Header.Set("Authorization", "token "+p.githubToken)
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Editor-Version", copilotEditorVersion)
	req.Header.Set("Editor-Plugin-Version", copilotEditorPluginVersion)
	req.Header.Set("User-Agent", copilotUserAgent)

	resp, err := p.httpClient.Do(req)
	if err != nil {
		return copilotTokenEntry{}, false, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "copilot_upstream_unreachable",
			Message: "Failed to reach GitHub Copilot token exchange endpoint",
		}
	}
	defer resp.Body.Close()

	if (resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusNotFound) && p.hasModelsReadScope() {
		drainHTTPBody(resp.Body)
		return copilotTokenEntry{}, true, nil
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		drainHTTPBody(resp.Body)
		return copilotTokenEntry{}, false, &models.APIError{
			Status:         resp.StatusCode,
			UpstreamStatus: resp.StatusCode,
			Code:           "copilot_token_exchange_failed",
			Message:        fmt.Sprintf("GitHub Copilot token exchange returned HTTP %d", resp.StatusCode),
		}
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 256<<10))
	if err != nil {
		return copilotTokenEntry{}, false, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "copilot_token_exchange_failed",
			Message: "Failed to read GitHub Copilot token exchange response",
		}
	}
	defer ZeroBytes(body)

	var tokResp copilotTokenResponse
	if err := json.Unmarshal(body, &tokResp); err != nil || strings.TrimSpace(tokResp.Token) == "" {
		return copilotTokenEntry{}, false, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "copilot_token_exchange_failed",
			Message: "GitHub Copilot token exchange returned an invalid response",
		}
	}
	expiresAt := p.now().Add(25 * time.Minute)
	if tokResp.ExpiresAt > 0 {
		expiresAt = time.Unix(tokResp.ExpiresAt, 0)
	}
	apiBase := p.chatBaseURL
	if rawAPI := strings.TrimRight(strings.TrimSpace(tokResp.Endpoints.API), "/"); rawAPI != "" && isAllowedCopilotEndpointURL(rawAPI) {
		apiBase = rawAPI
	}
	return copilotTokenEntry{
		token:     strings.TrimSpace(tokResp.Token),
		apiBase:   apiBase,
		expiresAt: expiresAt,
	}, false, nil
}

func (p *CopilotUpstreamProvider) doChatRequest(ctx context.Context, req *models.ChatCompletionRequest, stream bool) (*http.Response, error) {
	if req == nil {
		return nil, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    "invalid_request_error",
			Code:    "invalid_request",
			Message: "request is required",
		}
	}
	model := normalizeCopilotModel(req.Model)
	if model == "" {
		return nil, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    "invalid_request_error",
			Code:    "missing_model",
			Message: "model is required for GitHub Copilot requests",
		}
	}
	payload := *req
	payload.Model = model
	payload.Stream = stream
	bodyBytes, err := payload.MarshalJSON()
	if err != nil {
		return nil, err
	}

	entry, useFallback, err := p.getCopilotToken(ctx, false)
	if err != nil {
		return nil, err
	}

	for attempt := 0; attempt < 2; attempt++ {
		var (
			endpoint string
			bearer   string
		)
		if useFallback {
			endpoint = strings.TrimRight(p.modelsBaseURL, "/") + "/chat/completions"
			bearer = p.githubToken
		} else {
			endpoint = strings.TrimRight(entry.apiBase, "/") + "/chat/completions"
			bearer = entry.token
		}
		if !isSafeOAuthURL(endpoint) {
			return nil, &models.APIError{
				Status:  http.StatusBadGateway,
				Code:    "copilot_unsafe_endpoint",
				Message: "GitHub Copilot chat endpoint must be a safe HTTPS URL",
			}
		}

		httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
		if err != nil {
			return nil, err
		}
		httpReq.Header.Set("Authorization", "Bearer "+bearer)
		httpReq.Header.Set("Content-Type", "application/json")
		if stream {
			httpReq.Header.Set("Accept", "text/event-stream")
		} else {
			httpReq.Header.Set("Accept", "application/json")
		}
		if !useFallback {
			httpReq.Header.Set("Editor-Version", copilotEditorVersion)
			httpReq.Header.Set("Editor-Plugin-Version", copilotEditorPluginVersion)
			httpReq.Header.Set("Copilot-Integration-Id", copilotIntegrationID)
			httpReq.Header.Set("User-Agent", copilotUserAgent)
		}

		var resp *http.Response
		if stream {
			resp, err = common.DoStream(p.httpClient, httpReq)
		} else {
			resp, err = p.httpClient.Do(httpReq)
		}
		if err != nil {
			return nil, &models.APIError{
				Status:  http.StatusBadGateway,
				Code:    "copilot_upstream_unreachable",
				Message: "Failed to reach GitHub Copilot upstream",
			}
		}
		if resp.StatusCode == http.StatusUnauthorized && !useFallback && attempt == 0 {
			drainHTTPBody(resp.Body)
			if closeErr := resp.Body.Close(); closeErr != nil {
				return nil, &models.APIError{
					Status:  http.StatusBadGateway,
					Code:    "copilot_upstream_error",
					Message: "Failed to close GitHub Copilot response body",
				}
			}
			p.invalidateToken(entry.token)
			entry, useFallback, err = p.getCopilotToken(ctx, true)
			if err != nil {
				return nil, err
			}
			continue
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			drainHTTPBody(resp.Body)
			if closeErr := resp.Body.Close(); closeErr != nil {
				return nil, &models.APIError{
					Status:         resp.StatusCode,
					UpstreamStatus: resp.StatusCode,
					Code:           "copilot_upstream_error",
					Message:        fmt.Sprintf("GitHub Copilot upstream returned HTTP %d", resp.StatusCode),
				}
			}
			return nil, &models.APIError{
				Status:         resp.StatusCode,
				UpstreamStatus: resp.StatusCode,
				Code:           "copilot_upstream_error",
				Message:        fmt.Sprintf("GitHub Copilot upstream returned HTTP %d", resp.StatusCode),
			}
		}
		return resp, nil
	}

	return nil, &models.APIError{
		Status:  http.StatusBadGateway,
		Code:    "copilot_upstream_error",
		Message: "GitHub Copilot upstream authentication retry exhausted",
	}
}

// ChatCompletion executes a non-streaming chat completion request via GitHub Copilot
// (or GitHub Models when falling back for models:read-scoped tokens).
func (p *CopilotUpstreamProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	resp, err := p.doChatRequest(ctx, req, false)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	var out models.ChatCompletionResponse
	if err := answer.Decode(resp.Body, 4<<20, &out); err != nil {
		return nil, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "copilot_invalid_response",
			Message: "GitHub Copilot upstream returned invalid JSON",
		}
	}
	return &out, nil
}

// StreamChatCompletion streams chat completion chunks from GitHub Copilot SSE
// (or GitHub Models when falling back for models:read-scoped tokens).
func (p *CopilotUpstreamProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 32)
	errCh := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errCh)

		resp, err := p.doChatRequest(ctx, req, true)
		if err != nil {
			select {
			case errCh <- err:
			case <-ctx.Done():
			}
			return
		}
		defer resp.Body.Close()

		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), 4*1024*1024)
		var end common.StreamEnd
		finished := false // a finish_reason has arrived
		for scanner.Scan() {
			if ctx.Err() != nil {
				return // the caller reads the end of the call from ctx
			}
			line := strings.TrimSpace(scanner.Text())
			if !strings.HasPrefix(line, "data:") {
				continue
			}
			data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
			if data == "" {
				continue
			}
			if data == "[DONE]" {
				return
			}
			if err := answer.Check(data); err != nil {
				select {
				case errCh <- common.ReadError(err, 0, "GitHub Copilot upstream"):
				case <-ctx.Done():
				}
				return
			}
			var chunk models.StreamChunk
			if err := answer.UnmarshalEvent(ctx, data, &chunk); err != nil {
				continue
			}
			end.Sees(&chunk)
			for _, choice := range chunk.Choices {
				finished = finished || choice.FinishReason != nil && *choice.FinishReason != ""
			}
			select {
			case chunks <- chunk:
			case <-ctx.Done():
				return
			}
			answer.Taken(ctx, chunks, len(data))
		}
		if err := scanner.Err(); err != nil {
			// After a finish_reason the answer is complete, however its connection closes.
			if ctx.Err() == nil && !finished {
				errCh <- readError(err)
			}
			return
		}
		if broken := end.Err(ctx); broken != nil {
			errCh <- broken
		}
	}()

	return chunks, errCh
}
