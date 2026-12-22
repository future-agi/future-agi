package external

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"os"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// defaultExternalTimeout bounds one external-provider call when the rule
// sets none.
const defaultExternalTimeout = 5 * time.Second

// maxExternalDetailBytes bounds free-text provider detail copied into
// CheckResult.Message so third-party responses cannot bloat or inject
// control characters into gateway errors, headers, or logs.
const maxExternalDetailBytes = 512

// providerAdapter builds HTTP requests and parses responses for a specific provider.
type providerAdapter interface {
	buildRequest(ctx context.Context, text string) (*http.Request, error)
	parseResponse(body []byte) *guardrails.CheckResult
}

// tokenRefreshAdapter is implemented by adapters that cache an OAuth bearer
// token and can safely invalidate it on 401/403 when the refused token still
// matches the cached one and the refresh rate limit permits.
type tokenRefreshAdapter interface {
	invalidateToken(refusedToken string) bool
}

// ExternalGuardrail calls a third-party guardrail provider's API.
type ExternalGuardrail struct {
	name    string
	adapter providerAdapter
	retry   int
	client  *http.Client
	// configErr is why the rule cannot run (an org config that names an
	// environment reference), or nil. Check refuses every request while it is
	// set, failing closed rather than passing a request unchecked. An
	// invalid "judges" sets it too.
	configErr error
	// judges is the check's kind on the answer, as its config sets it
	// (guardrails.JudgesSays or JudgesShape), "" when unset; judgesSource
	// is how it was decided (guardrails.KindSet, KindNone or KindInvalid).
	judges, judgesSource string
}

// NewConfigFileRule creates an ExternalGuardrail from a rule in the
// gateway's own config file, the one constructor that reads the environment:
// a config-file rule is operator-trusted, so each adapter's string settings
// expand a whole-string ${VAR} from the gateway's environment
// (getStringConfig), and it keeps a plain client (a config.yaml check may
// point at the operator's own host, such as a presidio sidecar on localhost,
// without listing it), as it always has. Only the config.yaml registry loop
// calls it: anything an organization configures is built with New
// (orgconfig.go), which never reaches the environment and dials through the
// guarded egress dialer.
func NewConfigFileRule(name string, cfg map[string]interface{}) *ExternalGuardrail {
	return build(name, cfg, func(timeout time.Duration) *http.Client {
		return &http.Client{Timeout: timeout, CheckRedirect: netguard.RefuseRedirect}
	})
}

// NewForOrg creates an ExternalGuardrail for an organization's own config.
func NewForOrg(name string, cfg map[string]interface{}, allowPrivate bool) *ExternalGuardrail {
	for k, v := range cfg {
		if s, ok := v.(string); ok && strings.Contains(s, "${") {
			g := &ExternalGuardrail{name: name}
			g.configErr = fmt.Errorf("external guardrail %q: environment variable references are not allowed in org config (%s)", name, k)
			return g
		}
	}
	return build(name, cfg, func(timeout time.Duration) *http.Client {
		return &http.Client{
			Timeout:       timeout,
			Transport:     netguard.SharedTransport(allowPrivate),
			CheckRedirect: netguard.RefuseRedirect,
		}
	})
}

// build parses a rule into a guardrail and its provider adapter. Every
// adapter string setting goes through getStringConfig, which expands a
// whole-string ${VAR}; New calls it only for a config with no "${" in any
// top-level string, so for New that expansion never fires. Its client comes
// from mkClient once the timeout is known: the external call and
// crowdstrike's OAuth token call share it, so both go through the same guard.
func build(name string, cfg map[string]interface{}, mkClient func(time.Duration) *http.Client) *ExternalGuardrail {
	g := &ExternalGuardrail{
		name:         name,
		retry:        0,
		judgesSource: guardrails.KindNone,
	}
	timeout := defaultExternalTimeout

	judges, err := guardrails.ParseJudges(cfg)
	switch {
	case err != nil:
		g.judgesSource = guardrails.KindInvalid
		g.configErr = fmt.Errorf("external guardrail %q: %w", name, err)
	case judges != "":
		g.judges, g.judgesSource = judges, guardrails.KindSet
	}

	if cfg == nil {
		g.client = mkClient(timeout)
		return g
	}

	if g.configErr == nil {
		if err := validateExternalThresholds(name, cfg); err != nil {
			g.configErr = err
		}
	}

	if v, ok := cfg["retry"]; ok {
		switch n := v.(type) {
		case int:
			g.retry = n
		case float64:
			g.retry = int(n)
		}
	}
	if v, ok := cfg["timeout"].(string); ok {
		if d, err := time.ParseDuration(v); err == nil {
			timeout = d
		}
	}
	g.client = mkClient(timeout)

	provider, _ := cfg["provider"].(string)
	switch provider {
	case "lakera":
		g.adapter = newLakeraAdapter(cfg)
	case "azure_content_safety":
		g.adapter = newAzureAdapter(cfg)
	case "presidio":
		g.adapter = newPresidioAdapter(cfg)
	case "llama_guard":
		g.adapter = newLlamaGuardAdapter(cfg)
	case "bedrock_guardrails":
		g.adapter = newBedrockAdapter(cfg)
	case "hiddenlayer":
		g.adapter = newHiddenlayerAdapter(cfg)
	case "dynamoai":
		g.adapter = newDynamoaiAdapter(cfg)
	case "enkrypt":
		g.adapter = newEnkryptAdapter(cfg)
	case "ibm_ai":
		g.adapter = newIbmAdapter(cfg)
	case "pangea":
		g.adapter = newPangeaAdapter(cfg)
	case "zscaler":
		g.adapter = newZscalerAdapter(cfg)
	case "crowdstrike":
		g.adapter = newCrowdstrikeAdapter(cfg, g.client)
	case "aporia":
		g.adapter = newAporiaAdapter(cfg)
	case "lasso":
		g.adapter = newLassoAdapter(cfg)
	case "grayswan":
		g.adapter = newGrayswanAdapter(cfg)
	}

	return g
}

func (g *ExternalGuardrail) Name() string            { return g.name }
func (g *ExternalGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// KindUnknown marks the check as one whose kind the gateway cannot tell
// (guardrails.UnknownKindCheck): the external evaluator decides what it
// judges and its config sets no "judges". It then does not read a model's
// refusal, as in production.
func (g *ExternalGuardrail) KindUnknown() bool { return g.judges == "" }

// JudgesShape marks the check as one that judges the answer's shape
// (guardrails.ShapeCheck): its config's "judges" is "shape".
func (g *ExternalGuardrail) JudgesShape() bool { return g.judges == guardrails.JudgesShape }

// KindSource says how the check's kind was decided (guardrails.KindSourcer).
func (g *ExternalGuardrail) KindSource() string { return g.judgesSource }

// RealtimeReady refuses adapters whose provider-specific response envelopes do
// not yet distinguish unavailable/indeterminate responses from content approval.
// HTTP guardrail behavior is unchanged; speech must not release unchecked text.
func (g *ExternalGuardrail) RealtimeReady() error {
	return errors.New("external adapter realtime verdict validation is unsupported")
}

// Check evaluates text against the external provider.
func (g *ExternalGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	// A rule an org config could not build (an environment reference in its
	// config) fails closed: no call is made, and the request is refused at
	// any threshold, as an incomplete futureagi rule is.
	if g.configErr != nil {
		return &guardrails.CheckResult{Pass: false, Score: 1.0, Message: g.configErr.Error()}
	}
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	if g.adapter == nil {
		return guardrails.ExecutionFailure("external guardrail: no adapter configured")
	}

	var text string
	if input.Response != nil {
		text = extractOutputText(input)
	} else {
		text = extractInputText(ctx, input)
	}
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}

	respBody, err := g.callProvider(ctx, text)
	if err != nil {
		if errors.Is(err, guardrails.ErrMisconfigured) {
			return guardrails.ConfigurationFailure(fmt.Sprintf("external guardrail misconfigured: %v", err))
		}
		return guardrails.ExecutionFailure(fmt.Sprintf("external guardrail call failed: %v", err))
	}

	return g.adapter.parseResponse(respBody)
}

func (g *ExternalGuardrail) callProvider(ctx context.Context, text string) ([]byte, error) {
	var lastErr error
	attempts := 1 + g.retry
	for i := 0; i < attempts; i++ {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		default:
		}

		body, err := g.doCall(ctx, text)
		if err != nil {
			if errors.Is(err, guardrails.ErrMisconfigured) {
				return nil, err
			}
			lastErr = err
			continue
		}
		return body, nil
	}
	return nil, fmt.Errorf("failed after %d attempts: %w", attempts, lastErr)
}

func bearerTokenFromRequest(req *http.Request) string {
	auth := req.Header.Get("Authorization")
	const prefix = "Bearer "
	if len(auth) > len(prefix) && strings.EqualFold(auth[:len(prefix)], prefix) {
		return strings.TrimSpace(auth[len(prefix):])
	}
	return ""
}

// doCall makes one provider call. A failure that could carry where the
// gateway connected (the URL, a dial, DNS or proxy address) is reported
// through guardrails.CallError, which names neither: the message reaches the
// org whose request is checked.
func (g *ExternalGuardrail) doCall(ctx context.Context, text string) ([]byte, error) {
	return g.doCallOnce(ctx, text, true)
}

func (g *ExternalGuardrail) doCallOnce(ctx context.Context, text string, allowTokenRefresh bool) ([]byte, error) {
	req, err := g.adapter.buildRequest(ctx, text)
	if err != nil {
		return nil, guardrails.CallError(g.name, err)
	}

	resp, err := g.client.Do(req)
	if err != nil {
		return nil, guardrails.CallError(g.name, err)
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusUnauthorized {
		if allowTokenRefresh {
			if refresher, ok := g.adapter.(tokenRefreshAdapter); ok {
				if refresher.invalidateToken(bearerTokenFromRequest(req)) {
					body, retryErr := g.doCallOnce(ctx, text, false)
					if retryErr != nil {
						if errors.Is(retryErr, guardrails.ErrMisconfigured) {
							return nil, retryErr
						}
						// A failed re-mint (for example HTTP 429) must keep the
						// misconfigured/auth classification so block mode refuses
						// instead of failing open.
						return nil, fmt.Errorf("%w: token refresh after HTTP %d failed: %v", guardrails.ErrMisconfigured, resp.StatusCode, retryErr)
					}
					return body, nil
				}
			}
		}
		return nil, fmt.Errorf("%w: authentication failed (HTTP %d)", guardrails.ErrMisconfigured, resp.StatusCode)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("unexpected status %d", resp.StatusCode)
	}

	body, err := guardrails.ReadResponseBody(resp.Body)
	if err != nil {
		return nil, guardrails.CallError(g.name, err)
	}
	return body, nil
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

func extractContentText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return s
	}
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

// IsExternalProviderConfig returns true if the config specifies a supported external provider.
func IsExternalProviderConfig(cfg map[string]interface{}) bool {
	if cfg == nil {
		return false
	}
	provider, ok := cfg["provider"].(string)
	if !ok {
		return false
	}
	switch provider {
	case "lakera", "azure_content_safety", "presidio", "llama_guard", "bedrock_guardrails",
		"hiddenlayer", "dynamoai", "enkrypt", "ibm_ai", "pangea",
		"zscaler", "crowdstrike", "aporia", "lasso", "grayswan":
		return true
	}
	return false
}

func expandEnv(s string) string {
	if strings.HasPrefix(s, "${") && strings.HasSuffix(s, "}") {
		return os.Getenv(s[2 : len(s)-1])
	}
	return s
}

func getStringConfig(cfg map[string]interface{}, key, defaultVal string) string {
	if v, ok := cfg[key].(string); ok && v != "" {
		return expandEnv(v)
	}
	return defaultVal
}

func getStringSliceConfig(cfg map[string]interface{}, key string) []string {
	raw, ok := cfg[key]
	if !ok {
		return nil
	}
	switch v := raw.(type) {
	case []interface{}:
		result := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok {
				result = append(result, s)
			}
		}
		return result
	case []string:
		return v
	}
	return nil
}

func getFloatConfig(cfg map[string]interface{}, key string, defaultVal float64) float64 {
	if v, ok := cfg[key]; ok {
		switch n := v.(type) {
		case float64:
			return n
		case int:
			return float64(n)
		}
	}
	return defaultVal
}

// validateExternalThresholds rejects non-numeric, non-finite, or out-of-range
// [0, 1] threshold settings in an external provider config so misconfigured
// checks fail closed instead of silently bypassing or triggering on every call.
func validateExternalThresholds(name string, cfg map[string]interface{}) error {
	for _, key := range []string{"confidence_threshold", "score_threshold"} {
		raw, present := cfg[key]
		if !present || raw == nil {
			continue
		}
		var val float64
		switch n := raw.(type) {
		case float64:
			val = n
		case int:
			val = float64(n)
		default:
			return fmt.Errorf("external guardrail %q: %s must be a number in [0, 1]", name, key)
		}
		if math.IsNaN(val) || math.IsInf(val, 0) || val < 0 || val > 1 {
			return fmt.Errorf("external guardrail %q: %s must be finite and in [0, 1]", name, key)
		}
	}
	return nil
}

// boundExternalDetail normalizes ASCII control characters to spaces and caps
// provider-supplied detail text to maxBytes on a UTF-8 rune boundary.
func boundExternalDetail(s string, maxBytes int) string {
	var b strings.Builder
	b.Grow(min(len(s), maxBytes))
	for _, r := range s {
		if r < 0x20 || r == 0x7f {
			b.WriteByte(' ')
			continue
		}
		b.WriteRune(r)
	}
	cleaned := strings.TrimSpace(b.String())
	if maxBytes <= 0 || len(cleaned) <= maxBytes {
		return cleaned
	}
	const ellipsis = "..."
	if maxBytes <= len(ellipsis) {
		return cleaned[:maxBytes]
	}
	limit := maxBytes - len(ellipsis)
	for limit > 0 && !utf8.RuneStart(cleaned[limit]) {
		limit--
	}
	return strings.TrimRight(cleaned[:limit], " ") + ellipsis
}

func getIntConfig(cfg map[string]interface{}, key string, defaultVal int) int {
	if v, ok := cfg[key]; ok {
		switch n := v.(type) {
		case int:
			return n
		case float64:
			return int(n)
		}
	}
	return defaultVal
}

// makeJSONRequest creates a JSON POST request.
func makeJSONRequest(ctx context.Context, url string, payload interface{}, headers map[string]string) (*http.Request, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	return req, nil
}

// inputForPost creates a guardrails.CheckInput with a single user message for testing.
func inputForPost(content string) *guardrails.CheckInput {
	raw, _ := json.Marshal(content)
	return &guardrails.CheckInput{
		Response: &models.ChatCompletionResponse{
			Choices: []models.Choice{
				{Message: models.Message{Role: "assistant", Content: raw}},
			},
		},
		Request: &models.ChatCompletionRequest{Model: "test"},
	}
}
