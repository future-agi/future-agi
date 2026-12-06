package external

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// providerAdapter builds HTTP requests and parses responses for a specific provider.
type providerAdapter interface {
	buildRequest(ctx context.Context, text string) (*http.Request, error)
	parseResponse(body []byte) *guardrails.CheckResult
}

// ExternalGuardrail calls a third-party guardrail provider's API.
type ExternalGuardrail struct {
	name    string
	adapter providerAdapter
	retry   int
	client  *http.Client
	// missingCredential is set when the check calls the provider's own
	// service and the config leaves a credential it needs empty: every call
	// would be refused, so the check never runs.
	missingCredential bool
	// customEndpoint is set when the config points the check at an endpoint
	// other than the provider's own service (a self-hosted or proxied one).
	// Such an endpoint may need no credential, so the call is made; if it
	// answers 401 or 403, the check is misconfigured.
	customEndpoint bool
	// requestProblem is why no request the adapter builds could ever be
	// sent, found when the check is built (see preflight): an endpoint that
	// is not an absolute http or https URL with a host, a header net/http
	// refuses, or a destination the organization's network guard refuses.
	// Every call would fail before anything is sent, so the check never runs.
	requestProblem error
}

// requiredCredentials names, per provider, the config keys every request to
// the provider's own service needs. Without one that service refuses each
// call, so the check can never run as configured. A check pointed at an
// endpoint of its own (see customEndpoint) is not held to this list.
// Providers whose credential is optional (presidio, llama_guard,
// bedrock_guardrails) are not listed.
var requiredCredentials = map[string][]string{
	"lakera":               {"api_key"},
	"azure_content_safety": {"api_key"},
	"hiddenlayer":          {"api_key"},
	"dynamoai":             {"api_key"},
	"enkrypt":              {"api_key"},
	"ibm_ai":               {"api_key"},
	"zscaler":              {"api_key"},
	"aporia":               {"api_key"},
	"lasso":                {"api_key"},
	"grayswan":             {"api_key"},
	"pangea":               {"token"},
	"crowdstrike":          {"client_id", "client_secret"},
}

// lacksRequiredCredential reports whether cfg leaves a credential the provider
// needs empty (after "${NAME}" expansion for an operator's config).
func lacksRequiredCredential(provider string, cfg map[string]interface{}) bool {
	for _, key := range requiredCredentials[provider] {
		if strings.TrimSpace(getStringConfig(cfg, key, "")) == "" {
			return true
		}
	}
	return false
}

// endpointTarget is implemented by adapters whose config can point them at an
// endpoint other than the provider's own service. target is the endpoint the
// adapter calls (crowdstrike: the base URL its token and check requests share).
// zscaler's cloud and pangea's domain only pick one of the provider's own
// regions, so those adapters always call the provider's service.
type endpointTarget interface {
	target() string
}

func (a *lakeraAdapter) target() string      { return a.endpoint }
func (a *azureAdapter) target() string       { return a.endpoint }
func (a *hiddenlayerAdapter) target() string { return a.endpoint }
func (a *dynamoaiAdapter) target() string    { return a.endpoint }
func (a *enkryptAdapter) target() string     { return a.endpoint }
func (a *ibmAdapter) target() string         { return a.endpoint }
func (a *aporiaAdapter) target() string      { return a.endpoint }
func (a *lassoAdapter) target() string       { return a.endpoint }
func (a *grayswanAdapter) target() string    { return a.endpoint }
func (a *crowdstrikeAdapter) target() string { return a.baseURL }

// pointsAtCustomEndpoint reports whether adapter, built from a config, calls
// an endpoint other than the one the same provider calls with no endpoint
// configured. A config that writes out the provider's default endpoint (as
// the dashboard form does) still calls the provider's own service.
func pointsAtCustomEndpoint(provider string, adapter providerAdapter) bool {
	configured, ok := adapter.(endpointTarget)
	if !ok {
		return false
	}
	vendor, ok := buildAdapter(provider, map[string]interface{}{}, nil).(endpointTarget)
	if !ok {
		return false
	}
	return !sameEndpoint(provider, configured.target(), vendor.target())
}

// sameEndpoint reports whether two of provider's endpoints name the same
// request target (see canonicalEndpoint): spellings that send the same call to
// the same resource (a default port written out, the scheme or host in
// another case, a trailing slash, a trailing dot on the host, the version
// query IBM appends itself, a fragment, which is never sent) match; another
// path, path case or query does not. An endpoint that does not parse as an
// absolute URL matches only itself, trimmed and without case.
func sameEndpoint(provider, a, b string) bool {
	dropQueryKey := vendorQueryKeys[provider]
	ca, okA := canonicalEndpoint(a, dropQueryKey)
	cb, okB := canonicalEndpoint(b, dropQueryKey)
	if okA && okB {
		return ca == cb
	}
	trim := func(s string) string { return strings.TrimRight(strings.TrimSpace(s), "/") }
	return strings.EqualFold(trim(a), trim(b))
}

// New creates an ExternalGuardrail from the operator's rule config
// (config.yaml). A string value written as "${NAME}" is replaced with the
// environment value NAME.
func New(name string, cfg map[string]interface{}) *ExternalGuardrail {
	return newGuardrail(name, expandConfig(cfg), nil, nil)
}

// NewForOrg creates an ExternalGuardrail from an organization's own rule
// config. Values are used as written, never read from the gateway's
// environment, and every request (the adapter's token request included) goes
// through netguard: an endpoint that is or resolves to a loopback, link-local
// or metadata address (or a private one, unless allowPrivate) is refused
// before anything is sent. As with New, a redirect is never followed. An
// endpoint whose host is such an address written out (or a metadata name) is
// refused by that check on every call, so it is known when the check is built
// to be a configuration problem, not an outage.
func NewForOrg(name string, cfg map[string]interface{}, allowPrivate bool) *ExternalGuardrail {
	return newGuardrail(name, cfg, netguard.SharedTransport(allowPrivate), &orgGuard{allowPrivate: allowPrivate})
}

// orgGuard is the network guard an organization's check sends through, as
// preflight needs it: whether private addresses are allowed.
type orgGuard struct {
	allowPrivate bool
}

// newGuardrail builds the guardrail from cfg as given. transport, when not
// nil, carries every request the guardrail makes; guard, when not nil, is the
// network guard that transport applies. No request the guardrail makes
// follows a redirect, so its keys and headers reach only the host it names.
func newGuardrail(name string, cfg map[string]interface{}, transport http.RoundTripper, guard *orgGuard) *ExternalGuardrail {
	g := &ExternalGuardrail{
		name:   name,
		retry:  0,
		client: &http.Client{Timeout: 5 * time.Second, Transport: transport, CheckRedirect: netguard.RefuseRedirect},
	}

	if cfg == nil {
		return g
	}

	if n, ok := guardrails.RetryCount(cfg["retry"]); ok {
		g.retry = n
	}
	if v, ok := cfg["timeout"].(string); ok {
		if d, err := time.ParseDuration(v); err == nil {
			g.client.Timeout = d
		}
	}

	provider, _ := cfg["provider"].(string)
	g.adapter = buildAdapter(provider, cfg, transport)
	g.customEndpoint = pointsAtCustomEndpoint(provider, g.adapter)
	g.missingCredential = !g.customEndpoint && lacksRequiredCredential(provider, cfg)
	g.requestProblem = preflight(g.adapter, guard)

	return g
}

// errInvalidHeader marks a configured value (a key, a token or an account id)
// that net/http refuses to send in a header: a CR, LF or other control
// character in it. Its text never quotes the value.
var errInvalidHeader = errors.New("a configured value cannot be sent in a request header")

// errRefusedDestination marks a configured endpoint whose host the
// organization's network guard refuses before any lookup (see
// netguard.RefusedLiteral). Its text never quotes the endpoint.
var errRefusedDestination = errors.New("configured endpoint is not allowed")

// requestPreviewer is implemented by an adapter whose buildRequest makes a
// call of its own (crowdstrike asks for an access token first).
// previewRequests builds, without sending anything or touching any cached
// token, every request one check sends.
type requestPreviewer interface {
	previewRequests(ctx context.Context) ([]*http.Request, error)
}

// preflight builds, without sending them, the requests a check with adapter
// sends for an empty text, and returns why they could never be sent, or nil.
// Every request the adapter builds for any text has the same URL, method and
// headers, so what fails here fails on every call:
//   - errInvalidEndpoint: the URL (endpoint, region or domain, and any id
//     the adapter puts in its path) does not build an absolute http or https
//     URL with a host, or names a port outside 1-65535;
//   - errInvalidHeader: a header name or value net/http refuses;
//   - errRefusedDestination: guard, an organization's network guard, refuses
//     the host before any lookup.
//
// A name that needs a lookup is left to the guard when the request is sent.
func preflight(adapter providerAdapter, guard *orgGuard) error {
	if adapter == nil {
		return nil
	}
	ctx := context.Background()
	var requests []*http.Request
	if p, ok := adapter.(requestPreviewer); ok {
		built, err := p.previewRequests(ctx)
		if err != nil {
			return errInvalidEndpoint
		}
		requests = built
	} else {
		req, err := adapter.buildRequest(ctx, "")
		if err != nil {
			return errInvalidEndpoint
		}
		requests = []*http.Request{req}
	}
	for _, req := range requests {
		if !guardrails.ValidPort(req.URL) {
			// newPostRequest refuses such a URL already; checked on the
			// built URL again so no adapter can bypass it.
			return errInvalidEndpoint
		}
		if !guardrails.ValidHeaders(req.Header) {
			return errInvalidHeader
		}
		if guard != nil && netguard.RefusedLiteral(req.URL.Hostname(), guard.allowPrivate) {
			return errRefusedDestination
		}
	}
	return nil
}

// requestProblemMessage is the configuration failure Check reports for a
// requestProblem. It names no configured value.
func requestProblemMessage(err error) string {
	switch {
	case errors.Is(err, errInvalidHeader):
		return "external guardrail: a configured credential cannot be sent in a request header"
	case errors.Is(err, errRefusedDestination):
		return "external guardrail: configured endpoint is not allowed"
	}
	return "external guardrail: invalid configured endpoint"
}

// buildAdapter returns provider's adapter built from cfg, or nil for an
// unknown provider. transport, when not nil, carries crowdstrike's token
// request.
func buildAdapter(provider string, cfg map[string]interface{}, transport http.RoundTripper) providerAdapter {
	switch provider {
	case "lakera":
		return newLakeraAdapter(cfg)
	case "azure_content_safety":
		return newAzureAdapter(cfg)
	case "presidio":
		return newPresidioAdapter(cfg)
	case "llama_guard":
		return newLlamaGuardAdapter(cfg)
	case "bedrock_guardrails":
		return newBedrockAdapter(cfg)
	case "hiddenlayer":
		return newHiddenlayerAdapter(cfg)
	case "dynamoai":
		return newDynamoaiAdapter(cfg)
	case "enkrypt":
		return newEnkryptAdapter(cfg)
	case "ibm_ai":
		return newIbmAdapter(cfg)
	case "pangea":
		return newPangeaAdapter(cfg)
	case "zscaler":
		return newZscalerAdapter(cfg)
	case "crowdstrike":
		a := newCrowdstrikeAdapter(cfg)
		a.transport = transport
		return a
	case "aporia":
		return newAporiaAdapter(cfg)
	case "lasso":
		return newLassoAdapter(cfg)
	case "grayswan":
		return newGrayswanAdapter(cfg)
	}
	return nil
}

func (g *ExternalGuardrail) Name() string            { return g.name }
func (g *ExternalGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// UnknownProvider reports whether the config names no provider this package
// has an adapter for (guardrails.UnknownProviderCheck). Such a check can never
// run; the gateway's misconfigured_action alone decides what happens to it.
func (g *ExternalGuardrail) UnknownProvider() bool { return g.adapter == nil }

// MissingCredential reports whether the check calls the provider's own
// service with a credential it needs left empty: every call would be
// refused, so the check can never run as configured.
func (g *ExternalGuardrail) MissingCredential() bool { return g.missingCredential }

// ConfigurationProblem reports whether the check is known, without any call,
// never to run as configured (guardrails.ConfigurationProblemCheck): it lacks
// a credential its provider's own service needs, a request it would build
// could never be sent (see preflight: its URL, an empty default endpoint as
// llama_guard's included, is not an absolute http or https URL with a host;
// a header holds a value net/http refuses; an organization's check names an
// address its network guard refuses), or its retry count is negative, which
// leaves no attempt. Like a check whose provider is unknown, the gateway's
// misconfigured_action alone decides it: warn leaves it out of the request
// and reports it, block refuses it before the provider is called.
func (g *ExternalGuardrail) ConfigurationProblem() bool {
	return g.adapter != nil && (g.missingCredential || g.requestProblem != nil || g.retry < 0)
}

// RealtimeReady refuses adapters whose provider-specific response envelopes do
// not yet distinguish unavailable/indeterminate responses from content approval.
// HTTP guardrail behavior is unchanged; speech must not release unchecked text.
func (g *ExternalGuardrail) RealtimeReady() error {
	return errors.New("external adapter realtime verdict validation is unsupported")
}

// Check evaluates text against the external provider.
func (g *ExternalGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	if g.adapter == nil {
		// An unknown or missing provider can never run: a configuration
		// failure. Under misconfigured_action=warn the gateway leaves such an
		// org check, key policy's Enforce check or rule out instead of running
		// it (see UnknownProvider), so for those this is reached in block
		// mode, where it is refused. A monitor policy's check only records it.
		return guardrails.ConfigurationFailure("external guardrail: no adapter configured")
	}

	var text string
	if input.Response != nil {
		text = extractOutputText(input)
	} else {
		text = extractInputText(input)
	}
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}
	if g.missingCredential {
		// Nothing is sent: the provider would refuse the call. The message
		// names no configured value.
		return guardrails.ConfigurationFailure("external guardrail: missing required credential")
	}
	if g.retry < 0 {
		// A negative retry count leaves no attempt: nothing would be sent.
		return guardrails.ConfigurationFailure("external guardrail: invalid retry count")
	}
	if g.requestProblem != nil {
		// Nothing is sent: the request could never be.
		return guardrails.ConfigurationFailure(requestProblemMessage(g.requestProblem))
	}

	respBody, err := g.callProvider(ctx, text)
	if errors.Is(err, errInvalidEndpoint) {
		return guardrails.ConfigurationFailure("external guardrail: invalid configured endpoint")
	}
	if g.customEndpoint && errors.Is(err, errAuthRejected) {
		// The configured endpoint answered 401 or 403: it refuses the
		// credential as configured (or its absence) on every call. The
		// message names neither the endpoint nor the status.
		return guardrails.ConfigurationFailure("external guardrail: configured endpoint refused the credential")
	}
	if err != nil {
		return guardrails.ExecutionFailure(fmt.Sprintf("external guardrail call failed: %v", err))
	}

	return g.adapter.parseResponse(respBody)
}

func (g *ExternalGuardrail) callProvider(ctx context.Context, text string) ([]byte, error) {
	var lastErr error
	attempts := 1 + g.retry
	refreshed := false
	for i := 0; i < attempts; i++ {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		default:
		}

		body, err := g.doCall(ctx, text)
		if errors.Is(err, errTokenRejected) {
			if refreshed {
				// A token was already replaced for this check and the
				// endpoint refused that too: another attempt would only ask
				// for one more. At most one refresh per check.
				return nil, err
			}
			// The endpoint refused the access token the adapter had cached,
			// not its credentials: the token was dropped, so this call gets
			// a new one. Once per check, outside the retries.
			refreshed = true
			body, err = g.doCall(ctx, text)
			if errors.Is(err, errTokenRejected) {
				// The new token was refused too: stop here rather than let
				// a retry ask for another. At the provider's own service
				// this stays an execution failure (see Check).
				return nil, err
			}
		}
		if errors.Is(err, errInvalidEndpoint) || (g.customEndpoint && errors.Is(err, errAuthRejected)) {
			return nil, err // the same endpoint fails on every attempt
		}
		if err != nil {
			lastErr = err
			continue
		}
		return body, nil
	}
	return nil, fmt.Errorf("failed after %d attempts: %w", attempts, lastErr)
}

func (g *ExternalGuardrail) doCall(ctx context.Context, text string) ([]byte, error) {
	req, err := g.adapter.buildRequest(ctx, text)
	if err != nil {
		return nil, err
	}

	resp, err := g.client.Do(req)
	if err != nil {
		return nil, redactURLError(err)
	}
	defer resp.Body.Close()

	if isAuthRejection(resp.StatusCode) {
		if d, ok := g.adapter.(tokenDropper); ok && d.dropToken(strings.TrimPrefix(req.Header.Get("Authorization"), "Bearer ")) {
			return nil, fmt.Errorf("%w (HTTP %d)", errTokenRejected, resp.StatusCode)
		}
		return nil, fmt.Errorf("%w (HTTP %d)", errAuthRejected, resp.StatusCode)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("unexpected status %d", resp.StatusCode)
	}

	return guardrails.ReadResponseBody(resp.Body)
}

// tokenDropper is implemented by an adapter that caches an access token
// (crowdstrike). dropToken is told the token a refused request carried; it
// forgets that token if it is still cached and reports whether a new token is
// worth one more try.
type tokenDropper interface {
	dropToken(token string) bool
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

// NamesProvider reports whether cfg names a provider at all, known or not.
// The gateway builds every such config that no other check claims as an
// external check, so one whose provider is unknown is not silently skipped:
// misconfigured_action decides it (warn: left out of the request and
// reported; block: refused), whatever fail_open says.
func NamesProvider(cfg map[string]interface{}) bool {
	provider, ok := cfg["provider"].(string)
	return ok && strings.TrimSpace(provider) != ""
}

func expandEnv(s string) string {
	if strings.HasPrefix(s, "${") && strings.HasSuffix(s, "}") {
		return os.Getenv(s[2 : len(s)-1])
	}
	return s
}

// expandConfig returns a copy of an operator's cfg with each top-level string
// value passed through expandEnv. It is never applied to an organization's
// config.
func expandConfig(cfg map[string]interface{}) map[string]interface{} {
	if cfg == nil {
		return nil
	}
	out := make(map[string]interface{}, len(cfg))
	for k, v := range cfg {
		if s, ok := v.(string); ok {
			out[k] = expandEnv(s)
			continue
		}
		out[k] = v
	}
	return out
}

func getStringConfig(cfg map[string]interface{}, key, defaultVal string) string {
	if v, ok := cfg[key].(string); ok && v != "" {
		return v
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

// errInvalidEndpoint marks a configured endpoint that is not an absolute http or
// https URL. Its text never quotes the endpoint, which may carry a credential.
var errInvalidEndpoint = errors.New("invalid configured endpoint")

// errAuthRejected marks an endpoint answer of 401 or 403. From a configured
// endpoint of its own (customEndpoint) it is a configuration failure; from the
// provider's own service it stays an execution failure, as before.
var errAuthRejected = errors.New("authentication failed")

// errTokenRejected is an errAuthRejected answer to a request that carried an
// access token the adapter had cached and has now dropped (see tokenDropper).
var errTokenRejected = fmt.Errorf("%w: access token refused", errAuthRejected)

func isAuthRejection(status int) bool {
	return status == http.StatusUnauthorized || status == http.StatusForbidden
}

// newPostRequest creates a POST request to a configured endpoint. An endpoint
// that does not parse, is not an absolute http or https URL, or names a port
// outside 1-65535 (which parses, but no request can reach) is reported as
// errInvalidEndpoint before anything is sent. Every adapter builds its
// requests here, so preflight (which builds them at construction) finds such
// an endpoint a configuration problem, not an outage fail_open decides.
func newPostRequest(ctx context.Context, url string, body io.Reader) (*http.Request, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, body)
	if err != nil {
		return nil, errInvalidEndpoint
	}
	if (req.URL.Scheme != "http" && req.URL.Scheme != "https") || req.URL.Host == "" || !guardrails.ValidPort(req.URL) {
		return nil, errInvalidEndpoint
	}
	return req, nil
}

// makeJSONRequest creates a JSON POST request.
func makeJSONRequest(ctx context.Context, url string, payload interface{}, headers map[string]string) (*http.Request, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := newPostRequest(ctx, url, bytes.NewReader(body))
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
