package futureagi

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// FutureAGIGuardrail calls Future AGI's evaluation API for ML-based guardrail checks.
type FutureAGIGuardrail struct {
	name      string
	evalIDs   []string
	apiKey    string
	secretKey string
	baseURL   string
	callType  string
	maxTokens int
	retry     int
	client    *http.Client
}

// evalRequest is the payload sent to the evaluation API.
type evalRequest struct {
	Inputs []evalInput           `json:"inputs"`
	Config map[string]evalConfig `json:"config"`
}

type evalInput struct {
	Input     string `json:"input"`
	CallType  string `json:"call_type,omitempty"`
	MaxTokens int    `json:"max_tokens,omitempty"`
}

type evalConfig struct {
	CallType  string `json:"call_type,omitempty"`
	MaxTokens int    `json:"max_tokens,omitempty"`
}

// evalResponse is the top-level API response.
type evalResponse struct {
	Result []evalResultGroup `json:"result"`
}

type evalResultGroup struct {
	Evaluations []evaluation `json:"evaluations"`
}

type evaluation struct {
	Name       string      `json:"name"`
	Output     interface{} `json:"output"`
	Reason     string      `json:"reason"`
	Runtime    float64     `json:"runtime"`
	OutputType string      `json:"outputType"`
	EvalID     string      `json:"evalId"`
}

// defaultBaseURL is the evaluation API a config without base_url uses.
const defaultBaseURL = "https://api.futureagi.com"

// New creates a FutureAGIGuardrail from the operator's rule config
// (config.yaml). api_key, secret_key and base_url written as "${NAME}" are
// replaced with the environment value NAME, and the keys and base_url the
// config leaves out come from FI_API_KEY, FI_SECRET_KEY and FI_BASE_URL.
func New(name string, cfg map[string]interface{}) *FutureAGIGuardrail {
	return newGuardrail(name, cfg, true, nil)
}

// NewForOrg creates a FutureAGIGuardrail from an organization's own rule
// config. Values are used as written: nothing is read from the gateway's
// environment, so a config without both keys makes the check unavailable
// (the organization's fail_open setting decides) and never sends the
// gateway's own keys. Requests go through netguard: a base_url that is or
// resolves to a loopback, link-local or metadata address (or a private one,
// unless allowPrivate) is refused before anything is sent. No request follows
// a redirect, so the keys reach only base_url's host.
//
// The one exception is the platform's own evaluation API. The control plane
// fills an organization's check with its own base URL, which on a self-hosted
// install is often http://localhost:8000. When base_url is exactly one of
// platformOrigins or https://api.futureagi.com (scheme, host and port, with no
// path, user information, query or fragment), the check connects the way the
// operator's checks do, and FI_BASE_URL replaces https://api.futureagi.com as
// it does for them. The keys are still only the organization's own.
func NewForOrg(name string, cfg map[string]interface{}, allowPrivate bool, platformOrigins ...string) *FutureAGIGuardrail {
	g := newGuardrail(name, cfg, false, netguard.SharedTransport(allowPrivate))
	if isPlatformOrigin(g.baseURL, append([]string{defaultBaseURL}, platformOrigins...)) {
		g.client.Transport = nil
		if g.baseURL == defaultBaseURL {
			if envURL := os.Getenv("FI_BASE_URL"); envURL != "" {
				g.baseURL = envURL
			}
		}
	}
	return g
}

// isPlatformOrigin reports whether raw names exactly one of origins: the same
// scheme, host and port, with nothing else in raw but an optional "/" path.
// A "?" or "#" anywhere, even with nothing after it, is something else.
// Loopback hosts (localhost, 127.0.0.0/8, ::1) count as one host.
func isPlatformOrigin(raw string, origins []string) bool {
	if strings.ContainsAny(raw, "?#") {
		return false
	}
	u, err := url.Parse(raw)
	if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.ForceQuery ||
		(u.Path != "" && u.Path != "/") || u.Opaque != "" {
		return false
	}
	key, ok := originKey(u)
	if !ok {
		return false
	}
	for _, origin := range origins {
		o, err := url.Parse(strings.TrimSpace(origin))
		if err != nil || o.User != nil {
			continue
		}
		if k, ok := originKey(o); ok && k == key {
			return true
		}
	}
	return false
}

// originKey is scheme://host:port with the scheme's default port filled in,
// the host lower-cased without a trailing dot, and any loopback host written
// as "loopback".
func originKey(u *url.URL) (string, bool) {
	scheme := strings.ToLower(u.Scheme)
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	if (scheme != "http" && scheme != "https") || host == "" {
		return "", false
	}
	port := u.Port()
	if port == "" {
		port = map[string]string{"http": "80", "https": "443"}[scheme]
	}
	if host == "localhost" {
		host = "loopback"
	} else if ip := net.ParseIP(host); ip != nil && ip.IsLoopback() {
		host = "loopback"
	}
	return scheme + "://" + host + ":" + port, true
}

// newGuardrail builds the guardrail from cfg. operator says cfg is the
// operator's own config, which may read the environment. transport, when not
// nil, carries every request the guardrail makes. No request follows a
// redirect.
func newGuardrail(name string, cfg map[string]interface{}, operator bool, transport http.RoundTripper) *FutureAGIGuardrail {
	g := &FutureAGIGuardrail{
		name:      name,
		baseURL:   defaultBaseURL,
		callType:  "protect",
		maxTokens: 10,
		retry:     0,
		client:    &http.Client{Timeout: 15 * time.Second, Transport: transport, CheckRedirect: netguard.RefuseRedirect},
	}
	value := func(s string) string { return s }
	if operator {
		value = expandEnv
	}

	if cfg == nil {
		return g
	}

	if v, ok := cfg["eval_ids"]; ok {
		switch arr := v.(type) {
		case []interface{}:
			for _, item := range arr {
				if s, ok := item.(string); ok && s != "" {
					g.evalIDs = append(g.evalIDs, s)
				}
			}
		case []string:
			for _, s := range arr {
				if s != "" {
					g.evalIDs = append(g.evalIDs, s)
				}
			}
		}
	}
	if len(g.evalIDs) == 0 {
		if v, ok := cfg["eval_id"].(string); ok && v != "" {
			g.evalIDs = []string{v}
		}
	}
	if v, ok := cfg["api_key"].(string); ok {
		g.apiKey = value(v)
	}
	if v, ok := cfg["secret_key"].(string); ok {
		g.secretKey = value(v)
	}
	if v, ok := cfg["base_url"].(string); ok && v != "" {
		g.baseURL = value(v)
	}
	if v, ok := cfg["call_type"].(string); ok && v != "" {
		g.callType = v
	}
	if v, ok := cfg["retry"]; ok {
		switch n := v.(type) {
		case int:
			g.retry = n
		case float64:
			g.retry = int(n)
		}
	}
	if v, ok := cfg["max_tokens"]; ok {
		switch n := v.(type) {
		case int:
			g.maxTokens = n
		case float64:
			g.maxTokens = int(n)
		}
	}
	if v, ok := cfg["timeout"].(string); ok {
		if d, err := time.ParseDuration(v); err == nil {
			g.client.Timeout = d
		}
	}

	if !operator {
		return g
	}

	// The operator's config falls back to the environment for keys and URL.
	if g.apiKey == "" {
		g.apiKey = os.Getenv("FI_API_KEY")
	}
	if g.secretKey == "" {
		g.secretKey = os.Getenv("FI_SECRET_KEY")
	}
	if g.baseURL == defaultBaseURL {
		if envURL := os.Getenv("FI_BASE_URL"); envURL != "" {
			g.baseURL = envURL
		}
	}

	return g
}

func (g *FutureAGIGuardrail) Name() string            { return g.name }
func (g *FutureAGIGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// RealtimeReady refuses unavailable checks before a speech provider is dialed.
func (g *FutureAGIGuardrail) RealtimeReady() error {
	u, err := url.Parse(g.baseURL)
	if strings.TrimSpace(g.apiKey) == "" || strings.TrimSpace(g.secretKey) == "" || len(g.evalIDs) == 0 || err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") || g.retry < 0 {
		return fmt.Errorf("%w: evaluation credentials, URL or ids are unavailable", guardrails.ErrRealtimeUnavailable)
	}
	seen := make(map[string]bool)
	for _, id := range g.evalIDs {
		if strings.TrimSpace(id) == "" || seen[id] {
			return fmt.Errorf("%w: evaluation ids are invalid", guardrails.ErrRealtimeUnavailable)
		}
		seen[id] = true
	}
	return nil
}

// Check evaluates text against the Future AGI evaluation API.
func (g *FutureAGIGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	if g.apiKey == "" || g.secretKey == "" {
		return guardrails.ExecutionFailure("futureagi guardrail: missing api_key or secret_key")
	}
	if len(g.evalIDs) == 0 {
		return guardrails.ConfigurationFailure("futureagi guardrail: missing eval_id")
	}

	// Determine text to evaluate.
	var text string
	if input.Response != nil {
		text = extractOutputText(input)
	} else {
		text = extractInputText(input)
	}
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}

	seen := make(map[string]bool, len(g.evalIDs))
	for _, id := range g.evalIDs {
		if seen[id] {
			return guardrails.ExecutionFailure("duplicate requested evaluation identity")
		}
		seen[id] = true
	}

	// The evaluation API runs one template per request, so each selected
	// template gets its own request and its own validated verdict.
	verdicts := make([]templateVerdict, len(g.evalIDs))
	var wg sync.WaitGroup
	for i, id := range g.evalIDs {
		wg.Add(1)
		go func(i int, id string) {
			defer wg.Done()
			verdicts[i] = g.evaluate(ctx, text, id)
		}(i, id)
	}
	wg.Wait()
	result := combineVerdicts(verdicts)
	for _, v := range verdicts {
		if v.realtimeErr != nil {
			result.RealtimeErr = v.realtimeErr
			break
		}
	}
	return result
}

// templateVerdict is the outcome of evaluating one template.
type templateVerdict struct {
	resp        *evalResponse
	err         error
	realtimeErr error
}

func (g *FutureAGIGuardrail) evaluate(ctx context.Context, text, id string) templateVerdict {
	resp, err := g.callAPI(ctx, text, id)
	if err != nil {
		return templateVerdict{err: fmt.Errorf("futureagi evaluation failed: %w", err)}
	}
	unidentified := hasUnidentifiedEvaluation(resp)
	if err := validateEvaluations(resp, []string{id}); err != nil {
		return templateVerdict{err: err}
	}
	verdict := templateVerdict{resp: resp}
	// Realtime checks also require a single result group, and an evaluation
	// id on each verdict whenever several templates are configured.
	if len(resp.Result) != 1 {
		verdict.realtimeErr = errors.New("evaluation result envelope is incomplete")
	} else if unidentified && len(g.evalIDs) > 1 {
		verdict.realtimeErr = errors.New("evaluation identity is missing")
	}
	return verdict
}

func hasUnidentifiedEvaluation(resp *evalResponse) bool {
	if resp == nil {
		return false
	}
	for _, group := range resp.Result {
		for _, ev := range group.Evaluations {
			if ev.EvalID == "" {
				return true
			}
		}
	}
	return false
}

// combineVerdicts fails the check when any template reports Failed, even if
// another template could not be evaluated. Otherwise an evaluation error is
// reported as an execution failure, so the organization's fail_open setting
// decides, and the check passes only when every template passed.
func combineVerdicts(verdicts []templateVerdict) *guardrails.CheckResult {
	for _, v := range verdicts {
		if v.err != nil {
			continue
		}
		if result := parseResult(v.resp); result.Err == nil && !result.Pass {
			return result
		}
	}
	for _, v := range verdicts {
		if v.err != nil {
			return guardrails.ExecutionFailure(v.err.Error())
		}
	}
	if len(verdicts) == 0 {
		return guardrails.ExecutionFailure("no evaluation results")
	}
	return parseResult(verdicts[0].resp)
}

// extractInputText concatenates all message contents from the request.
func extractInputText(input *guardrails.CheckInput) string {
	if input.Request == nil || len(input.Request.Messages) == 0 {
		return ""
	}
	var parts []string
	for _, msg := range input.Request.Messages {
		text := extractContentText(msg.Content)
		if text != "" {
			parts = append(parts, text)
		}
	}
	return strings.Join(parts, "\n")
}

// extractOutputText concatenates all choice message contents from the response.
func extractOutputText(input *guardrails.CheckInput) string {
	if input.Response == nil || len(input.Response.Choices) == 0 {
		return ""
	}
	var parts []string
	for _, choice := range input.Response.Choices {
		text := extractContentText(choice.Message.Content)
		if text != "" {
			parts = append(parts, text)
		}
	}
	return strings.Join(parts, "\n")
}

// extractContentText extracts a string from json.RawMessage content.
// Content can be a JSON string or an array of content parts.
func extractContentText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	// Try string first.
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return s
	}
	// Try array of content parts.
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(raw, &parts); err == nil {
		var texts []string
		for _, p := range parts {
			if p.Type == "text" && p.Text != "" {
				texts = append(texts, p.Text)
			}
		}
		return strings.Join(texts, " ")
	}
	return ""
}

// callAPI sends one template's evaluation request to Future AGI.
func (g *FutureAGIGuardrail) callAPI(ctx context.Context, text, evalID string) (*evalResponse, error) {
	payload := evalRequest{
		Inputs: []evalInput{
			{Input: text, CallType: g.callType, MaxTokens: g.maxTokens},
		},
		Config: map[string]evalConfig{evalID: {CallType: g.callType}},
	}

	body, err := json.Marshal(payload)
	if err != nil {
		return nil, fmt.Errorf("marshal request: %w", err)
	}

	url := strings.TrimRight(g.baseURL, "/") + "/sdk/api/v1/eval/"

	var lastErr error
	attempts := 1 + g.retry
	for i := 0; i < attempts; i++ {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		default:
		}

		resp, err := g.doRequest(ctx, url, body)
		if err != nil {
			lastErr = err
			continue
		}
		return resp, nil
	}

	return nil, fmt.Errorf("failed after %d attempts: %w", attempts, lastErr)
}

func (g *FutureAGIGuardrail) doRequest(ctx context.Context, url string, body []byte) (*evalResponse, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}

	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Api-Key", g.apiKey)
	req.Header.Set("X-Secret-Key", g.secretKey)

	resp, err := g.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusForbidden {
		return nil, fmt.Errorf("authentication failed (HTTP 403)")
	}
	if resp.StatusCode == http.StatusBadRequest {
		return nil, fmt.Errorf("bad request (HTTP 400)")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("unexpected status %d", resp.StatusCode)
	}

	respBody, err := guardrails.ReadResponseBody(resp.Body)
	if err != nil {
		return nil, fmt.Errorf("read response: %w", err)
	}

	var result evalResponse
	if err := json.Unmarshal(respBody, &result); err != nil {
		return nil, fmt.Errorf("parse response: %w", err)
	}

	return &result, nil
}

// parseResult maps the evaluation API response to a CheckResult.
// When multiple eval_ids are checked, the result fails if any single eval fails;
// the failing eval's reason and details are surfaced.
func parseResult(resp *evalResponse) *guardrails.CheckResult {
	if resp == nil || len(resp.Result) == 0 {
		return guardrails.ExecutionFailure("no evaluation results")
	}

	var firstEval *evaluation
	var firstFail *evaluation

	for i := range resp.Result {
		for j := range resp.Result[i].Evaluations {
			eval := &resp.Result[i].Evaluations[j]
			if firstEval == nil {
				firstEval = eval
			}
			if isFailedOutput(eval.Output) && firstFail == nil {
				firstFail = eval
			}
		}
	}

	if firstFail != nil {
		return buildResult(firstFail, false, 1.0)
	}
	if firstEval != nil {
		return buildResult(firstEval, true, 0.0)
	}
	return guardrails.ExecutionFailure("no evaluation results")
}

func isFailedOutput(output interface{}) bool {
	switch v := output.(type) {
	case string:
		return strings.EqualFold(v, "failed")
	case bool:
		return v
	}
	return false
}

func buildResult(eval *evaluation, pass bool, score float64) *guardrails.CheckResult {
	return &guardrails.CheckResult{
		Pass:    pass,
		Score:   score,
		Message: eval.Reason,
		Details: map[string]interface{}{
			"eval_id":     eval.EvalID,
			"eval_name":   eval.Name,
			"runtime_ms":  eval.Runtime,
			"output_type": eval.OutputType,
			"output":      eval.Output,
		},
	}
}

// IsFutureAGIConfig returns true if the config map has provider set to "futureagi".
func IsFutureAGIConfig(cfg map[string]interface{}) bool {
	if cfg == nil {
		return false
	}
	provider, ok := cfg["provider"].(string)
	return ok && provider == "futureagi"
}

// expandEnv replaces ${VAR_NAME} with the environment variable value.
func expandEnv(s string) string {
	if strings.HasPrefix(s, "${") && strings.HasSuffix(s, "}") {
		return os.Getenv(s[2 : len(s)-1])
	}
	return s
}
