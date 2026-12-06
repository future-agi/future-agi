package webhook

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// WebhookGuardrail calls an external HTTP endpoint for guardrail checks.
type WebhookGuardrail struct {
	name    string
	url     string
	method  string
	headers map[string]string
	retry   int
	client  *http.Client
	// guarded is set for an organization's webhook, whose requests go
	// through netguard; allowPrivate is that guard's setting.
	guarded      bool
	allowPrivate bool
}

// webhookRequest is the payload sent to the webhook.
type webhookRequest struct {
	Request  interface{}       `json:"request,omitempty"`
	Response interface{}       `json:"response,omitempty"`
	Metadata map[string]string `json:"metadata,omitempty"`
}

// webhookResponse is the expected response from the webhook.
type webhookResponse struct {
	Pass    bool                   `json:"pass"`
	Score   float64                `json:"score"`
	Message string                 `json:"message"`
	Details map[string]interface{} `json:"details,omitempty"`
}

// UnmarshalJSON requires a real verdict while retaining the optional legacy score.
func (wr *webhookResponse) UnmarshalJSON(data []byte) error {
	type fields webhookResponse
	var value fields
	if err := json.Unmarshal(data, &value); err != nil {
		return err
	}
	var verdict struct {
		Pass  *bool           `json:"pass"`
		Score json.RawMessage `json:"score"`
	}
	if err := json.Unmarshal(data, &verdict); err != nil {
		return err
	}
	if verdict.Pass == nil {
		return fmt.Errorf("webhook requires a boolean pass")
	}
	if len(verdict.Score) > 0 && string(verdict.Score) == "null" {
		return fmt.Errorf("webhook score must be numeric")
	}
	if math.IsNaN(value.Score) || math.IsInf(value.Score, 0) || value.Score < 0 || value.Score > 1 {
		return fmt.Errorf("webhook score must be finite and in [0,1]")
	}
	*wr = webhookResponse(value)
	return nil
}

// New creates a WebhookGuardrail from rule config. It never follows a
// redirect, so its headers reach only the url's host.
func New(name string, cfg map[string]interface{}) *WebhookGuardrail {
	g := &WebhookGuardrail{
		name:   name,
		method: "POST",
		retry:  0,
		client: &http.Client{Timeout: 10 * time.Second, CheckRedirect: netguard.RefuseRedirect},
	}

	if cfg != nil {
		if v, ok := cfg["url"].(string); ok {
			g.url = v
		}
		if v, ok := cfg["method"].(string); ok {
			g.method = v
		}
		if v, ok := cfg["headers"]; ok {
			if m, ok := v.(map[string]interface{}); ok {
				g.headers = make(map[string]string, len(m))
				for k, hv := range m {
					if s, ok := hv.(string); ok {
						g.headers[k] = s
					}
				}
			}
		}
		if n, ok := guardrails.RetryCount(cfg["retry"]); ok {
			g.retry = n
		}
	}

	return g
}

// NewForOrg creates a WebhookGuardrail from an organization's own rule config.
// Its requests go through netguard, so a url that is or resolves to a
// loopback, link-local or metadata address (or a private one, unless
// allowPrivate) is refused before anything is sent. As with New, a redirect
// is never followed. A url whose host is such an address written out (or a
// metadata name) is refused on every call, so it is a configuration problem
// (see ConfigurationProblem), not an outage.
func NewForOrg(name string, cfg map[string]interface{}, allowPrivate bool) *WebhookGuardrail {
	g := New(name, cfg)
	g.client.Transport = netguard.SharedTransport(allowPrivate)
	g.guarded, g.allowPrivate = true, allowPrivate
	return g
}

func (g *WebhookGuardrail) Name() string            { return g.name }
func (g *WebhookGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// RealtimeReady validates configuration without contacting the dependency.
func (g *WebhookGuardrail) RealtimeReady() error {
	if g.ConfigurationProblem() {
		return fmt.Errorf("%w: webhook is not configured", guardrails.ErrRealtimeUnavailable)
	}
	return nil
}

// ConfigurationProblem reports whether the check is known, without any call,
// never to run as configured (guardrails.ConfigurationProblemCheck): its url
// is missing, empty or not an absolute http or https URL with a host and a
// port in 1-65535, its
// method or one of its headers (a name that is not a token, a value with a
// CR, LF or other control character) is one net/http refuses (so every
// request fails before it is sent), its retry count is negative (so no
// attempt is made), or, for an organization's webhook, its url's host is an
// address or name the network guard refuses before any lookup. The
// gateway's misconfigured_action alone decides such a check: warn leaves it
// out of the request and reports it, block refuses it before any content is
// sent.
func (g *WebhookGuardrail) ConfigurationProblem() bool {
	return g.configProblem() != ""
}

// configProblem is the configuration failure Check reports for a check that
// can never run as configured, or "" for one that can. It names no
// configured value: a url or header may carry a credential.
func (g *WebhookGuardrail) configProblem() string {
	switch {
	case !g.urlUsable():
		return "webhook guardrail: missing or invalid url"
	case !g.methodUsable():
		return "webhook guardrail: invalid method"
	case g.retry < 0:
		// No attempt would be made, so nothing would be sent.
		return "webhook guardrail: invalid retry count"
	case !g.headersUsable():
		return "webhook guardrail: a configured header cannot be sent"
	case g.destinationRefused():
		return "webhook guardrail: url is not allowed"
	}
	return ""
}

// headersUsable reports whether net/http sends every configured header: each
// name a token, each value free of control characters but a tab.
func (g *WebhookGuardrail) headersUsable() bool {
	for name, value := range g.headers {
		if !guardrails.ValidHeaderName(name) || !guardrails.ValidHeaderValue(value) {
			return false
		}
	}
	return true
}

// destinationRefused reports whether an organization's webhook names a host
// its network guard refuses before any lookup (netguard.RefusedLiteral): a
// loopback, link-local or metadata address written out, a private one
// unless allowed, or a metadata service's name. A name that needs a lookup
// is checked when the request is sent.
func (g *WebhookGuardrail) destinationRefused() bool {
	if !g.guarded {
		return false
	}
	u, err := url.Parse(g.url)
	return err == nil && netguard.RefusedLiteral(u.Hostname(), g.allowPrivate)
}

// urlUsable reports whether the configured url is an absolute http or https
// URL with a host and, when it names a port, one in 1-65535 (a port outside
// that range parses but can never be dialled). The port judged is the one
// net/http dials: the url is built into a request as doRequest builds it,
// and that request's URL is checked. Building drops a port marker with no
// digits after it, so "host:65536:" parses with no port but dials 65536.
// A host that ends in such a marker (an empty port, "host:" or
// "host:65536:") is refused outright: its port reads one way to the parser
// and another way to the dialler.
func (g *WebhookGuardrail) urlUsable() bool {
	u, err := url.Parse(g.url)
	if err != nil || strings.HasSuffix(u.Host, ":") {
		return false
	}
	req, err := http.NewRequest(http.MethodPost, g.url, nil)
	if err != nil {
		return false
	}
	built := req.URL
	return built.Host != "" && (built.Scheme == "http" || built.Scheme == "https") && guardrails.ValidPort(built)
}

// methodUsable reports whether net/http builds a request with the configured
// method. An empty method means GET there. Nothing is sent.
func (g *WebhookGuardrail) methodUsable() bool {
	_, err := http.NewRequest(g.method, "http://localhost/", nil)
	return err == nil
}

// Check calls the webhook endpoint.
func (g *WebhookGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil {
		return errorResult("webhook requires input")
	}
	// A check that can never run as configured is a configuration failure
	// (see guardrails.ErrGuardrailMisconfigured), with nothing sent. The
	// message never names the url or a header, which may carry a credential.
	if problem := g.configProblem(); problem != "" {
		return guardrails.ConfigurationFailure(problem)
	}

	payload := webhookRequest{
		Metadata: input.Metadata,
	}
	if input.Request != nil {
		payload.Request = input.Request
	}
	if input.Response != nil {
		payload.Response = input.Response
	}

	body, err := json.Marshal(payload)
	if err != nil {
		return errorResult(fmt.Sprintf("failed to marshal webhook payload: %v", err))
	}

	var lastErr error
	attempts := 1 + g.retry
	for i := 0; i < attempts; i++ {
		select {
		case <-ctx.Done():
			return errorResult("webhook check cancelled")
		default:
		}

		result, err := g.doRequest(ctx, body)
		if err != nil {
			lastErr = err
			continue
		}
		return result
	}

	return errorResult(fmt.Sprintf("webhook failed after %d attempts: %v", attempts, lastErr))
}

func (g *WebhookGuardrail) doRequest(ctx context.Context, body []byte) (*guardrails.CheckResult, error) {
	// A request or transport error names the url, whose user info, query or
	// fragment can carry a credential: those are cut from it before the error
	// reaches a log line or the check's message.
	req, err := http.NewRequestWithContext(ctx, g.method, g.url, bytes.NewReader(body))
	if err != nil {
		return nil, netguard.RedactURLError(err)
	}

	req.Header.Set("Content-Type", "application/json")
	for k, v := range g.headers {
		req.Header.Set(k, v)
	}

	resp, err := g.client.Do(req)
	if err != nil {
		return nil, netguard.RedactURLError(err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("webhook returned status %d", resp.StatusCode)
	}

	respBody, err := guardrails.ReadResponseBody(resp.Body)
	if err != nil {
		return nil, fmt.Errorf("failed to read webhook response: %v", err)
	}

	var wr webhookResponse
	if err := json.Unmarshal(respBody, &wr); err != nil {
		return nil, fmt.Errorf("failed to parse webhook response: %v", err)
	}

	// Availability stays separate from the legacy HTTP score/pass contract.
	// A realtime decision uses the exact fields that were validated, never the
	// case-insensitive struct decoder's interpretation of an ambiguous envelope.
	pass, score, unavailable := exactVerdict(respBody)
	if unavailable == nil {
		wr.Pass, wr.Score = pass, score
	}
	return &guardrails.CheckResult{
		RealtimeErr: unavailable,
		Pass:        wr.Pass,
		Score:       wr.Score,
		Message:     wr.Message,
		Details:     wr.Details,
	}, nil
}

// exactVerdict accepts one JSON object with unique, exact-case protected keys.
// An absent score preserves the historical zero-score threshold semantics.
func exactVerdict(body []byte) (bool, float64, error) {
	decoder := json.NewDecoder(bytes.NewReader(body))
	start, err := decoder.Token()
	if err != nil || start != json.Delim('{') {
		return false, 0, errors.New("webhook verdict must be an object")
	}
	fields := make(map[string]json.RawMessage)
	for decoder.More() {
		token, err := decoder.Token()
		if err != nil {
			return false, 0, err
		}
		key, ok := token.(string)
		if !ok {
			return false, 0, errors.New("invalid webhook verdict key")
		}
		for _, protected := range []string{"pass", "score", "message", "details"} {
			if strings.EqualFold(key, protected) && key != protected {
				return false, 0, errors.New("webhook verdict has a protected key alias")
			}
		}
		if _, exists := fields[key]; exists {
			return false, 0, errors.New("webhook verdict has a duplicate key")
		}
		var value json.RawMessage
		if err := decoder.Decode(&value); err != nil {
			return false, 0, err
		}
		fields[key] = value
	}
	if _, err := decoder.Token(); err != nil {
		return false, 0, err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return false, 0, errors.New("webhook verdict has trailing data")
	}
	var pass *bool
	if json.Unmarshal(fields["pass"], &pass) != nil || pass == nil {
		return false, 0, errors.New("webhook did not return a boolean pass verdict")
	}
	score := 0.0
	if raw, present := fields["score"]; present {
		var value *float64
		if json.Unmarshal(raw, &value) != nil || value == nil || math.IsNaN(*value) || math.IsInf(*value, 0) || *value < 0 || *value > 1 {
			return false, 0, errors.New("webhook returned an invalid score")
		}
		score = *value
	}
	return *pass, score, nil
}

func errorResult(msg string) *guardrails.CheckResult {
	return &guardrails.CheckResult{
		Err:     fmt.Errorf("%s", msg),
		Pass:    false,
		Score:   1.0,
		Message: msg,
	}
}

// IsWebhookConfig returns true if the config map contains a "url" key,
// indicating it should be handled as a webhook guardrail.
func IsWebhookConfig(cfg map[string]interface{}) bool {
	if cfg == nil {
		return false
	}
	_, ok := cfg["url"].(string)
	return ok
}
