package external

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

const defaultCrowdstrikeRefreshMinInterval = 30 * time.Second

type crowdstrikeAdapter struct {
	clientID          string
	clientSecret      string
	baseURL           string
	severityThreshold int
	// client is the external guardrail's client, so the OAuth token call
	// goes through the same guard as the guard-chat call: an
	// org-set base_url cannot reach a loopback or metadata token endpoint.
	client *http.Client

	// refreshMinInterval bounds how often a refused token may trigger a cache
	// invalidation and re-mint. Zero falls back to defaultCrowdstrikeRefreshMinInterval.
	refreshMinInterval time.Duration
	nowFn              func() time.Time

	mu          sync.Mutex
	cachedToken string
	tokenExpiry time.Time
	lastRefresh time.Time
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

func newCrowdstrikeAdapter(cfg map[string]interface{}, client *http.Client) *crowdstrikeAdapter {
	return &crowdstrikeAdapter{
		clientID:           getStringConfig(cfg, "client_id", ""),
		clientSecret:       getStringConfig(cfg, "client_secret", ""),
		baseURL:            getStringConfig(cfg, "base_url", "https://api.crowdstrike.com"),
		severityThreshold:  getIntConfig(cfg, "severity_threshold", 3),
		client:             client,
		refreshMinInterval: defaultCrowdstrikeRefreshMinInterval,
	}
}

func (a *crowdstrikeAdapter) now() time.Time {
	if a.nowFn != nil {
		return a.nowFn()
	}
	return time.Now()
}

func (a *crowdstrikeAdapter) minRefreshInterval() time.Duration {
	if a.refreshMinInterval > 0 {
		return a.refreshMinInterval
	}
	return defaultCrowdstrikeRefreshMinInterval
}

// invalidateToken drops the cached token only when it still matches the token
// refused by the guard endpoint and the per-adapter refresh interval has elapsed.
// It returns true when the caller may perform a single retry with a freshly
// minted token.
func (a *crowdstrikeAdapter) invalidateToken(refusedToken string) bool {
	if refusedToken == "" {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()

	if a.cachedToken != refusedToken {
		return false
	}
	now := a.now()
	if !a.lastRefresh.IsZero() && now.Sub(a.lastRefresh) < a.minRefreshInterval() {
		return false
	}
	a.cachedToken = ""
	a.tokenExpiry = time.Time{}
	a.lastRefresh = now
	return true
}

func (a *crowdstrikeAdapter) getToken(ctx context.Context) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()

	now := a.now()
	if a.cachedToken != "" && now.Before(a.tokenExpiry) {
		return a.cachedToken, nil
	}

	url := strings.TrimRight(a.baseURL, "/") + "/oauth2/token"
	payload := fmt.Sprintf("client_id=%s&client_secret=%s&grant_type=client_credentials", a.clientID, a.clientSecret)

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, strings.NewReader(payload))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")

	resp, err := a.client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return "", fmt.Errorf("%w: crowdstrike oauth failed: HTTP %d", guardrails.ErrMisconfigured, resp.StatusCode)
	}
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("crowdstrike oauth failed: HTTP %d", resp.StatusCode)
	}

	var tokenResp crowdstrikeTokenResponse
	if err := answer.Decode(resp.Body, 1<<20, &tokenResp); err != nil {
		return "", fmt.Errorf("failed to decode token response: %w", err)
	}
	if tokenResp.AccessToken == "" {
		return "", fmt.Errorf("crowdstrike oauth failed: no access_token in token response")
	}

	a.cachedToken = tokenResp.AccessToken
	a.tokenExpiry = a.now().Add(time.Duration(tokenResp.ExpiresIn-60) * time.Second)
	return a.cachedToken, nil
}

func (a *crowdstrikeAdapter) buildRequest(ctx context.Context, text string) (*http.Request, error) {
	token, err := a.getToken(ctx)
	if err != nil {
		// %w keeps a dial, DNS or proxy error findable, so the caller's
		// guardrails.CallError reports the failure without its address.
		return nil, fmt.Errorf("crowdstrike auth failed: %w", err)
	}

	url := strings.TrimRight(a.baseURL, "/") + "/aidr/aiguard/v1/guard_chat_completions"
	payload := crowdstrikeGuardRequest{
		GuardInput: crowdstrikeGuardInput{
			Messages: []crowdstrikeMessage{
				{Role: "user", Content: text},
			},
			EventType: "input",
		},
	}
	return makeJSONRequest(ctx, url, payload, map[string]string{
		"Authorization": "Bearer " + token,
	})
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
	sort.Strings(detectors)

	summary := boundExternalDetail(resp.Summary, maxExternalDetailBytes)
	msg := boundExternalDetail(fmt.Sprintf("crowdstrike blocked: %s — %s", strings.Join(detectors, ", "), summary), maxExternalDetailBytes)

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: msg,
		Details: map[string]interface{}{
			"blocked":     resp.Result.Blocked,
			"transformed": resp.Result.Transformed,
			"detectors":   detectors,
			"summary":     summary,
		},
	}
}
