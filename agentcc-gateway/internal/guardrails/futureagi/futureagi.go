package futureagi

import (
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

	"github.com/futureagi/agentcc-gateway/internal/evaltarget"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// defaultBaseURL is the evaluation API a rule that names no base_url calls,
// unless the operator set FI_BASE_URL.
const defaultBaseURL = "https://api.futureagi.com"

// defaultTimeout bounds one evaluation call when the rule sets none.
const defaultTimeout = 15 * time.Second

// FutureAGIGuardrail calls Future AGI's evaluation API for ML-based guardrail checks.
type FutureAGIGuardrail struct {
	name            string
	evalIDs         []string
	apiKey          string
	secretKey       string
	baseURL         string
	callType        string
	maxTokens       int
	retry           int
	client          *http.Client
	authMode        string
	serviceSecret   string
	operatorBackend bool
	// configErr is why the rule cannot call the evaluation API (a missing
	// key or eval id, an invalid "judges"), or nil. Check refuses every
	// request while it is set.
	configErr error
	// judges is the check's kind on the answer (guardrails.JudgesSays or
	// JudgesShape), "" when unknown; judgesSource is how it was decided
	// (guardrails.KindSet, KindDerived, KindNone or KindInvalid).
	judges, judgesSource string
}

// NewConfigFileRule creates a FutureAGIGuardrail from a rule in the gateway's
// own config file, the one constructor that reads the environment. A
// config-file rule is operator-trusted, so a ${VAR} api_key, secret_key or
// base_url is expanded from the gateway's environment, the convenience
// config.yaml rules have always had, and it keeps a plain client (a
// config.yaml rule may name the operator's own evaluation API on a private or
// loopback address without listing it), as it always has. A rule that lacks a
// key or an eval id is still built, so the registry can hold it, but its Check
// refuses every request; ValidateConfig reports the same fault up front. Only
// the config.yaml registry loop and ValidateConfig call it: anything an
// organization configures is built with New (orgconfig.go), which reads no
// environment and dials through the guarded egress dialer.
func NewConfigFileRule(name string, cfg map[string]interface{}) *FutureAGIGuardrail {
	return build(name, cfg, expandEnv, plainClient)
}

// plainClient is NewConfigFileRule's client, and New's for the operator's own
// backend (FI_BASE_URL): no egress guard.
func plainClient(timeout time.Duration, _ bool) *http.Client {
	return &http.Client{Timeout: timeout, CheckRedirect: netguard.RefuseRedirect}
}

// NewForOrg creates a FutureAGIGuardrail for an organization's own config.
func NewForOrg(name string, cfg map[string]interface{}, allowPrivate bool, platformOrigins ...string) *FutureAGIGuardrail {
	g := build(name, cfg, func(s string) string { return s }, func(timeout time.Duration, _ bool) *http.Client {
		return &http.Client{
			Timeout:       timeout,
			Transport:     netguard.SharedTransport(allowPrivate),
			CheckRedirect: netguard.RefuseRedirect,
		}
	})
	if g.operatorBackend || isPlatformOrigin(g.baseURL, append([]string{defaultBaseURL}, platformOrigins...)) {
		g.client.Transport = nil
		if g.baseURL == defaultBaseURL {
			if envURL := os.Getenv("FI_BASE_URL"); envURL != "" {
				g.baseURL = envURL
			}
		}
	}
	return g
}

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

func originKey(u *url.URL) (string, bool) {
	scheme := strings.ToLower(u.Scheme)
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	if (scheme != "http" && scheme != "https") || host == "" {
		return "", false
	}
	port := u.Port()
	if port == "" {
		if scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	if host == "localhost" {
		host = "loopback"
	} else if ip := net.ParseIP(host); ip != nil && ip.IsLoopback() {
		host = "loopback"
	}
	return scheme + "://" + host + ":" + port, true
}

// build parses a rule into a guardrail. expand resolves each credential and
// base_url string: NewConfigFileRule expands ${VAR} from the environment; New
// keeps the value literal. The FI_BASE_URL fallback for an unset base_url is
// operator configuration (it is never org-controllable and carries no org
// secret), so both keep it. The client comes from mkClient once the timeout
// and the destination are known; operatorBackend says the call goes to the
// operator's FI_BASE_URL rather than to a base_url the rule chose.
func build(name string, cfg map[string]interface{}, expand func(string) string, mkClient func(timeout time.Duration, operatorBackend bool) *http.Client) *FutureAGIGuardrail {
	g := &FutureAGIGuardrail{
		name:      name,
		baseURL:   defaultBaseURL,
		callType:  "protect",
		maxTokens: 10,
		retry:     0,
	}
	timeout := defaultTimeout

	// A nil cfg reads as empty: the rule is built with configErr set.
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
	if v, present := cfg["auth"]; present {
		var ok bool
		g.authMode, ok = v.(string)
		if !ok {
			g.authMode = "invalid"
		}
	}
	if g.authMode != "gateway_service" {
		if v, ok := cfg["api_key"].(string); ok {
			g.apiKey = expand(v)
		}
		if v, ok := cfg["secret_key"].(string); ok {
			g.secretKey = expand(v)
		}
	}
	if v, ok := cfg["base_url"].(string); ok && v != "" {
		g.baseURL = expand(v)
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
			timeout = d
		}
	}

	// A rule names its own credentials: a process-wide FI_API_KEY or
	// FI_SECRET_KEY would evaluate every org's traffic under one account.
	// The evaluation API's address is the operator's to set: FI_BASE_URL
	// stands in for the built-in default.
	if g.authMode == "gateway_service" {
		base, ok := cfg["base_url"].(string)
		g.baseURL, g.configErr = evaltarget.ServiceBase(expand(base), os.Getenv("FI_BASE_URL"))
		if _, present := cfg["base_url"]; present && !ok {
			g.configErr = fmt.Errorf("gateway_service base_url must be a string matching FI_BASE_URL")
		}
		g.operatorBackend = g.configErr == nil
		// Never resolve a rule-controlled secret or use a process-wide FI pair.
		g.serviceSecret = os.Getenv("AGENTCC_ADMIN_TOKEN")
	} else if envURL := os.Getenv("FI_BASE_URL"); envURL != "" {
		// Preserve the legacy pair mode's fallback and exact-match behavior.
		if g.baseURL == defaultBaseURL {
			g.baseURL = envURL
			g.operatorBackend = true
		} else if strings.TrimRight(g.baseURL, "/") == strings.TrimRight(envURL, "/") {
			g.operatorBackend = true
		}
	}
	g.client = mkClient(timeout, g.operatorBackend)
	if g.authMode == "gateway_service" {
		// net/http otherwise forwards custom auth headers on redirects, even
		// to a different origin. No redirect is part of the signed eval route.
		g.client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	}

	// The kind: the config's "judges", else derived from the rule's system
	// eval ids (systemEvalKind); an invalid "judges" fails the rule closed.
	judges, err := guardrails.ParseJudges(cfg)
	switch {
	case err != nil:
		g.judgesSource = guardrails.KindInvalid
		if g.configErr == nil {
			g.configErr = fmt.Errorf("futureagi guardrail %q: %w", name, err)
		}
	case judges != "":
		g.judges, g.judgesSource = judges, guardrails.KindSet
	default:
		g.judges = derivedJudges(g.evalIDs)
		g.judgesSource = guardrails.KindDerived
		if g.judges == "" {
			g.judgesSource = guardrails.KindNone
		}
	}

	if g.configErr == nil {
		g.configErr = g.validate()
	}
	return g
}

// ValidateConfig reports a missing pair in pair mode, a missing deployment
// signer or non-operator destination in gateway_service mode, or no eval id.
// Check refuses every request on a rule this rejects. The error names the
// rule and configuration fields, never a credential.
func ValidateConfig(name string, cfg map[string]any) error {
	return NewConfigFileRule(name, cfg).configErr
}

// validate is ValidateConfig over the parsed rule.
func (g *FutureAGIGuardrail) validate() error {
	var missing []string
	switch g.authMode {
	case "gateway_service":
		if !g.operatorBackend {
			return fmt.Errorf("futureagi guardrail %q requires the operator FI_BASE_URL for gateway_service", g.name)
		}
		if len(g.serviceSecret) < 32 {
			return fmt.Errorf("futureagi guardrail %q requires AGENTCC_ADMIN_TOKEN of at least 32 characters for gateway_service", g.name)
		}
	case "", "pair":
		if g.apiKey == "" {
			missing = append(missing, "api_key")
		}
		if g.secretKey == "" {
			missing = append(missing, "secret_key")
		}
	default:
		return fmt.Errorf("futureagi guardrail %q has unsupported auth (use pair or gateway_service)", g.name)
	}
	if len(g.evalIDs) == 0 {
		missing = append(missing, "eval_id or eval_ids")
	}
	if len(missing) == 0 {
		return nil
	}
	return fmt.Errorf("futureagi guardrail %q cannot run: missing %s (an unset ${VAR} counts as missing)",
		g.name, strings.Join(missing, ", "))
}

func (g *FutureAGIGuardrail) Name() string            { return g.name }
func (g *FutureAGIGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// KindUnknown marks the check as one whose kind the gateway cannot tell
// (guardrails.UnknownKindCheck): its config sets no "judges" and its eval
// ids are not all system evals of one kind (derivedJudges). It then does
// not read a model's refusal, as in production.
func (g *FutureAGIGuardrail) KindUnknown() bool { return g.judges == "" }

// JudgesShape marks the check as one that judges the answer's shape
// (guardrails.ShapeCheck): "judges" is "shape", or every eval id is a
// system eval that judges format or length.
func (g *FutureAGIGuardrail) JudgesShape() bool { return g.judges == guardrails.JudgesShape }

// KindSource says how the check's kind was decided (guardrails.KindSourcer).
func (g *FutureAGIGuardrail) KindSource() string { return g.judgesSource }

// RealtimeReady refuses unavailable checks before a speech provider is dialed:
// a rule ValidateConfig rejects (its credentials for the auth mode, or its eval
// ids), an unusable base URL, a negative retry or a duplicate or blank eval id.
func (g *FutureAGIGuardrail) RealtimeReady() error {
	u, err := url.Parse(g.baseURL)
	if g.configErr != nil || len(g.evalIDs) == 0 || err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") || g.retry < 0 {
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

// Check evaluates text against the Future AGI evaluation API. A rule that
// ValidateConfig rejects fails closed before anything else, with no call: a
// failure without a score, which triggers at any threshold.
func (g *FutureAGIGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if g.judgesSource == guardrails.KindInvalid && g.configErr != nil {
		return &guardrails.CheckResult{Pass: false, Score: 1.0, Message: g.configErr.Error()}
	}
	if g.configErr != nil {
		return guardrails.ConfigurationFailure(g.configErr.Error())
	}
	var principal evalPrincipal
	if g.authMode == "gateway_service" {
		var err error
		principal, err = requestPrincipal(ctx, input)
		if err != nil {
			return &guardrails.CheckResult{Pass: false, Message: err.Error()}
		}
	}
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	// Determine text to evaluate.
	var text string
	if input.Response != nil {
		text = extractOutputText(input)
	} else {
		text = extractInputText(ctx, input)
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
			verdicts[i] = g.evaluate(ctx, text, id, principal)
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

// evaluate sends one template's evaluation request: callAPI on a copy of g
// that names only id, with the request's principal (gateway_service).
func (g *FutureAGIGuardrail) evaluate(ctx context.Context, text, id string, principal evalPrincipal) templateVerdict {
	single := *g
	single.evalIDs = []string{id}
	resp, err := single.callAPI(ctx, text, principal)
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

// extractInputText is the text of the request's messages the service reads.
func extractInputText(ctx context.Context, input *guardrails.CheckInput) string {
	if input.Request == nil || len(input.Request.Messages) == 0 {
		return ""
	}
	// Each message's text and its tool calls' arguments
	// (guardrails.MessageText), so the service reads a value in a tool
	// call's arguments as it reads one in a message.
	var parts []string
	for i := range input.Request.Messages {
		if text, ok := guardrails.MessageText(ctx, &input.Request.Messages[i]); ok && text != "" {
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
