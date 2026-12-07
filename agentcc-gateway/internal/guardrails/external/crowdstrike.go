package external

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

type crowdstrikeAdapter struct {
	clientID          string
	clientSecret      string
	baseURL           string
	severityThreshold int

	// transport carries the token request; nil means the default transport.
	transport http.RoundTripper

	mu          sync.Mutex
	cachedToken string
	tokenExpiry time.Time
}

type crowdstrikeGuardRequest struct {
	GuardInput crowdstrikeGuardInput `json:"guard_input"`
}

type crowdstrikeGuardInput struct {
	Messages  []crowdstrikeMessage `json:"messages"`
	EventType string               `json:"event_type"`
}

type crowdstrikeMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

type crowdstrikeResponse struct {
	Status  string            `json:"status"`
	Summary string            `json:"summary"`
	Result  crowdstrikeResult `json:"result"`
}

type crowdstrikeResult struct {
	Blocked     bool                       `json:"blocked"`
	Transformed bool                       `json:"transformed"`
	Detectors   map[string]json.RawMessage `json:"detectors"`
}

type crowdstrikeTokenResponse struct {
	AccessToken string `json:"access_token"`
	ExpiresIn   int    `json:"expires_in"`
}

func newCrowdstrikeAdapter(cfg map[string]interface{}) *crowdstrikeAdapter {
	return &crowdstrikeAdapter{
		clientID:          getStringConfig(cfg, "client_id", ""),
		clientSecret:      getStringConfig(cfg, "client_secret", ""),
		baseURL:           getStringConfig(cfg, "base_url", "https://api.crowdstrike.com"),
		severityThreshold: getIntConfig(cfg, "severity_threshold", 3),
	}
}

func (a *crowdstrikeAdapter) getToken(ctx context.Context) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()

	if a.cachedToken != "" && time.Now().Before(a.tokenExpiry) {
		return a.cachedToken, nil
	}

	req, err := a.tokenRequest(ctx)
	if err != nil {
		return "", err
	}

	// The client secret reaches only the token URL: a redirect is refused.
	client := &http.Client{Timeout: 10 * time.Second, Transport: a.transport, CheckRedirect: netguard.RefuseRedirect}
	resp, err := client.Do(req)
	if err != nil {
		return "", redactURLError(err)
	}
	defer resp.Body.Close()

	if isAuthRejection(resp.StatusCode) {
		return "", fmt.Errorf("crowdstrike oauth failed: %w (HTTP %d)", errAuthRejected, resp.StatusCode)
	}
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("crowdstrike oauth failed: HTTP %d", resp.StatusCode)
	}

	var tokenResp crowdstrikeTokenResponse
	if err := json.NewDecoder(resp.Body).Decode(&tokenResp); err != nil {
		return "", fmt.Errorf("failed to decode token response: %v", err)
	}
	if tokenResp.AccessToken == "" {
		return "", fmt.Errorf("crowdstrike oauth failed: no access_token in token response")
	}

	a.cachedToken = tokenResp.AccessToken
	a.tokenExpiry = time.Now().Add(time.Duration(tokenResp.ExpiresIn-60) * time.Second)
	return a.cachedToken, nil
}

// dropToken forgets the cached access token if it is token, the one a check
// request carried when the check endpoint refused it (401 or 403), so the next
// request asks for a new one. An access token can be revoked before its local
// expiry while the client credentials still work. It reports whether a new
// token is worth one more try: true for any token the request carried, as
// another request may already have cached a newer one.
func (a *crowdstrikeAdapter) dropToken(token string) bool {
	if token == "" {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.cachedToken == token {
		a.cachedToken = ""
		a.tokenExpiry = time.Time{}
	}
	return true
}

// tokenRequest builds the request for an access token. Nothing is sent. A
// base URL with a fragment is refused (see refuseFragment): the token path
// appended after it would never be sent.
func (a *crowdstrikeAdapter) tokenRequest(ctx context.Context) (*http.Request, error) {
	if err := refuseFragment(a.baseURL); err != nil {
		return nil, err
	}
	tokenURL := strings.TrimRight(a.baseURL, "/") + "/oauth2/token"
	payload := fmt.Sprintf("client_id=%s&client_secret=%s&grant_type=client_credentials", a.clientID, a.clientSecret)

	req, err := newPostRequest(ctx, tokenURL, strings.NewReader(payload))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	return req, nil
}

func (a *crowdstrikeAdapter) buildRequest(ctx context.Context, text string) (*http.Request, error) {
	token, err := a.getToken(ctx)
	if err != nil {
		return nil, fmt.Errorf("crowdstrike auth failed: %w", err)
	}
	return a.checkRequest(ctx, token, text)
}

// checkRequest builds the check request for text, carrying token. Nothing is
// sent. A base URL with a fragment is refused, as tokenRequest refuses it.
func (a *crowdstrikeAdapter) checkRequest(ctx context.Context, token, text string) (*http.Request, error) {
	if err := refuseFragment(a.baseURL); err != nil {
		return nil, err
	}
	checkURL := strings.TrimRight(a.baseURL, "/") + "/aidr/aiguard/v1/guard_chat_completions"
	payload := crowdstrikeGuardRequest{
		GuardInput: crowdstrikeGuardInput{
			Messages: []crowdstrikeMessage{
				{Role: "user", Content: text},
			},
			EventType: "input",
		},
	}
	return makeJSONRequest(ctx, checkURL, payload, map[string]string{
		"Authorization": "Bearer " + token,
	})
}

// previewToken stands in for the access token in a previewed check request:
// the provider issues the real one, so only its place in the request is
// known before a call.
const previewToken = "preview"

// previewRequests builds the token request and the check request a check
// sends, without asking for a token or touching the cached one
// (requestPreviewer).
func (a *crowdstrikeAdapter) previewRequests(ctx context.Context) ([]*http.Request, error) {
	tokenReq, err := a.tokenRequest(ctx)
	if err != nil {
		return nil, err
	}
	checkReq, err := a.checkRequest(ctx, previewToken, "")
	if err != nil {
		return nil, err
	}
	return []*http.Request{tokenReq, checkReq}, nil
}

func (a *crowdstrikeAdapter) parseResponse(body []byte) *guardrails.CheckResult {
	if err := validateEnvelope(a, body); err != nil {
		return guardrails.ExecutionFailure(err.Error())
	}
	var resp crowdstrikeResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		return guardrails.ExecutionFailure(fmt.Sprintf("failed to parse crowdstrike response: %v", err))
	}

	if !resp.Result.Blocked {
		return &guardrails.CheckResult{Pass: true, Score: 0.0, Message: "content is safe"}
	}

	var detectors []string
	for name := range resp.Result.Detectors {
		detectors = append(detectors, name)
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: fmt.Sprintf("crowdstrike blocked: %s — %s", strings.Join(detectors, ", "), resp.Summary),
		Details: map[string]interface{}{
			"blocked":     resp.Result.Blocked,
			"transformed": resp.Result.Transformed,
			"detectors":   detectors,
			"summary":     resp.Summary,
		},
	}
}
