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

	"github.com/futureagi/agentcc-gateway/internal/credentials"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// webhookTimeout bounds one webhook call.
const webhookTimeout = 10 * time.Second

// Supported explicit actions in MCP webhook responses. Legacy webhooks that
// return only {pass, score, message} map pass=true to ActionContinue and
// pass=false to ActionBlock.
const (
	ActionContinue = "continue"
	ActionBlock    = "block"
	ActionOverride = "override"
)

// MCPHookPayload is the structured JSON payload sent to an external webhook
// guardrail during MCP tool execution (before_execute / after_execute).
type MCPHookPayload struct {
	Event     string            `json:"event"`
	Tool      string            `json:"tool"`
	ServerID  string            `json:"server_id,omitempty"`
	Arguments json.RawMessage   `json:"arguments,omitempty"`
	Result    json.RawMessage   `json:"result,omitempty"`
	Metadata  map[string]string `json:"metadata,omitempty"`
}

// MCPVerdict is the parsed webhook decision for an MCP hook call.
type MCPVerdict struct {
	Action            string                 `json:"action"`
	Pass              bool                   `json:"pass"`
	Score             float64                `json:"score,omitempty"`
	Message           string                 `json:"message,omitempty"`
	OverrideArguments json.RawMessage        `json:"override_arguments,omitempty"`
	OverrideResult    json.RawMessage        `json:"override_result,omitempty"`
	Details           map[string]interface{} `json:"details,omitempty"`
}

// WebhookGuardrail calls an external HTTP endpoint for guardrail checks.
type WebhookGuardrail struct {
	name    string
	url     string
	method  string
	headers map[string]string
	retry   int
	client  *http.Client
	// judges is the check's kind on the answer, as its config sets it
	// (guardrails.JudgesSays or JudgesShape), "" when unset; judgesSource
	// is how it was decided (guardrails.KindSet, KindNone or KindInvalid).
	judges, judgesSource string
	// configErr is why the rule cannot run (an invalid "judges"), or nil.
	// Check refuses every request while it is set, with no call.
	configErr error
}

// webhookRequest is the payload sent to the webhook.
type webhookRequest struct {
	Request  interface{}       `json:"request,omitempty"`
	Response interface{}       `json:"response,omitempty"`
	Metadata map[string]string `json:"metadata,omitempty"`
}

// webhookResponse is the expected response from a chat/LLM webhook.
// Legacy chat webhooks with boolean "pass" may include arbitrary extra fields
// (including legacy "action" strings such as "allow" or "flag") without failing
// parsing; when "pass" is absent, MCP-style action continue|block|override is
// accepted.
type webhookResponse struct {
	Pass              bool                   `json:"pass"`
	Score             float64                `json:"score"`
	Message           string                 `json:"message"`
	Details           map[string]interface{} `json:"details,omitempty"`
	Action            string                 `json:"-"`
	OverrideArguments json.RawMessage        `json:"override_arguments,omitempty"`
	OverrideResult    json.RawMessage        `json:"override_result,omitempty"`
}

// UnmarshalJSON requires a real verdict (boolean pass, or explicit MCP action
// when pass is omitted) while preserving full backwards compatibility for
// legacy chat webhooks returning {pass, score, message} with arbitrary extra
// keys (including non-string "action" values such as {"pass":true,"action":1}, P2-4).
func (wr *webhookResponse) UnmarshalJSON(data []byte) error {
	var raw struct {
		Pass              *bool                  `json:"pass"`
		Score             json.RawMessage        `json:"score"`
		Message           string                 `json:"message"`
		Details           map[string]interface{} `json:"details,omitempty"`
		Action            json.RawMessage        `json:"action,omitempty"`
		OverrideArguments json.RawMessage        `json:"override_arguments,omitempty"`
		OverrideResult    json.RawMessage        `json:"override_result,omitempty"`
	}
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	var score float64
	if len(raw.Score) > 0 {
		if bytes.Equal(bytes.TrimSpace(raw.Score), []byte("null")) {
			return fmt.Errorf("webhook score must be numeric")
		}
		if err := json.Unmarshal(raw.Score, &score); err != nil {
			return err
		}
	}
	if math.IsNaN(score) || math.IsInf(score, 0) || score < 0 || score > 1 {
		return fmt.Errorf("webhook score must be finite and in [0,1]")
	}

	result := webhookResponse{
		Score:             score,
		Message:           raw.Message,
		Details:           raw.Details,
		OverrideArguments: raw.OverrideArguments,
		OverrideResult:    raw.OverrideResult,
	}

	if raw.Pass == nil {
		if !isNonNullJSON(raw.Action) {
			return fmt.Errorf("webhook requires a boolean pass")
		}
		var actionStr string
		if err := json.Unmarshal(raw.Action, &actionStr); err != nil {
			return fmt.Errorf("webhook action must be a string")
		}
		passFromAction, err := validateMCPAction(actionStr, raw.OverrideArguments, raw.OverrideResult)
		if err != nil {
			return err
		}
		result.Action = actionStr
		result.Pass = passFromAction
	} else {
		result.Pass = *raw.Pass
		// Keep legacy chat webhooks with arbitrary extra "action" fields
		// (e.g. {"pass":true,"action":"allow"} or {"pass":true,"action":1})
		// working identically to before.
		if isNonNullJSON(raw.Action) {
			var actionStr string
			if json.Unmarshal(raw.Action, &actionStr) == nil {
				switch actionStr {
				case ActionContinue, ActionBlock, ActionOverride:
					result.Action = actionStr
				}
			}
		}
	}
	*wr = result
	return nil
}

func validateMCPAction(action string, overrideArgs, overrideResult json.RawMessage) (bool, error) {
	switch action {
	case ActionContinue:
		return true, nil
	case ActionBlock:
		return false, nil
	case ActionOverride:
		hasArgs := isNonNullJSON(overrideArgs)
		hasRes := isNonNullJSON(overrideResult)
		if !hasArgs && !hasRes {
			return false, fmt.Errorf("webhook override action requires override_arguments or override_result")
		}
		if hasArgs && !isJSONObject(overrideArgs) {
			return false, fmt.Errorf("webhook override_arguments must be a JSON object")
		}
		return true, nil
	default:
		return false, fmt.Errorf("webhook action must be continue, block, or override")
	}
}

func isNonNullJSON(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) > 0 && !bytes.Equal(trimmed, []byte("null"))
}

func isJSONObject(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) < 2 || trimmed[0] != '{' {
		return false
	}
	var obj map[string]json.RawMessage
	return json.Unmarshal(trimmed, &obj) == nil && obj != nil
}

// New creates a WebhookGuardrail from an organization's config. Its endpoint
// is caller-controlled, so the call goes through the gateway's guarded egress
// dialer (internal/mcp/egress): a loopback, private, link-local or
// cloud-metadata URL is refused unless the operator listed it in
// mcp.egress.private_allow, and redirects are re-checked.
// A nil dialer is the guard with no exceptions. It is
// the constructor the org-config factory uses.
func New(name string, cfg map[string]interface{}, dialer *egress.Dialer) *WebhookGuardrail {
	g := build(name, cfg)
	g.client = dialer.CallbackClient(webhookTimeout)
	return g
}

// NewConfigFileRule creates a WebhookGuardrail from a rule in the gateway's
// own config file. An operator-controlled endpoint is not egress-guarded (a
// config.yaml webhook may point at the operator's own host without listing
// it), as it always has. Only the config.yaml registry loop calls it.
func NewConfigFileRule(name string, cfg map[string]interface{}) *WebhookGuardrail {
	g := build(name, cfg)
	g.client = &http.Client{Timeout: webhookTimeout, CheckRedirect: netguard.RefuseRedirect}
	return g
}

// NewForOrg creates a WebhookGuardrail for an organization's own config.
func NewForOrg(name string, cfg map[string]interface{}, allowPrivate bool) *WebhookGuardrail {
	g := build(name, cfg)
	g.client = &http.Client{
		Timeout:       webhookTimeout,
		Transport:     netguard.SharedTransport(allowPrivate),
		CheckRedirect: netguard.RefuseRedirect,
	}
	return g
}

// build parses a rule into a WebhookGuardrail without its client; New and
// NewConfigFileRule set the client.
func build(name string, cfg map[string]interface{}) *WebhookGuardrail {
	g := &WebhookGuardrail{
		name:   name,
		method: "POST",
		retry:  0,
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
		if v, ok := cfg["retry"]; ok {
			switch n := v.(type) {
			case int:
				g.retry = n
			case float64:
				g.retry = int(n)
			}
		}
	}

	g.judgesSource = guardrails.KindNone
	judges, err := guardrails.ParseJudges(cfg)
	switch {
	case err != nil:
		g.judgesSource = guardrails.KindInvalid
		g.configErr = fmt.Errorf("webhook guardrail %q: %w", name, err)
	case judges != "":
		g.judges, g.judgesSource = judges, guardrails.KindSet
	}

	return g
}

func (g *WebhookGuardrail) Name() string            { return g.name }
func (g *WebhookGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// KindUnknown marks the check as one whose kind the gateway cannot tell
// (guardrails.UnknownKindCheck): its endpoint decides what it judges and
// its config sets no "judges". It then does not read a model's refusal, as
// in production.
func (g *WebhookGuardrail) KindUnknown() bool { return g.judges == "" }

// JudgesShape marks the check as one that judges the answer's shape
// (guardrails.ShapeCheck): its config's "judges" is "shape".
func (g *WebhookGuardrail) JudgesShape() bool { return g.judges == guardrails.JudgesShape }

// ReadsRawAnswer: the webhook gets the answer's JSON (guardrails.RawAnswerCheck).
func (g *WebhookGuardrail) ReadsRawAnswer() bool { return true }

// KindSource says how the check's kind was decided (guardrails.KindSourcer).
func (g *WebhookGuardrail) KindSource() string { return g.judgesSource }

// RealtimeReady validates configuration without contacting the dependency.
func (g *WebhookGuardrail) RealtimeReady() error {
	u, err := url.Parse(g.url)
	if err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") || g.retry < 0 {
		return fmt.Errorf("%w: webhook is not configured", guardrails.ErrRealtimeUnavailable)
	}
	return nil
}

// Check calls the webhook endpoint for LLM/chat guardrails. A rule whose config
// is invalid fails closed, with no call.
func (g *WebhookGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if g.configErr != nil {
		return &guardrails.CheckResult{Pass: false, Score: 1.0, Message: g.configErr.Error()}
	}
	if input == nil || g.url == "" {
		return errorResult("webhook requires input and URL")
	}

	payload := webhookRequest{
		Metadata: webhookMetadata(input.Metadata, input.CallerMetadataKeys),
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

		respBody, err := g.doRequest(ctx, body)
		if err != nil {
			lastErr = err
			continue
		}
		result, err := parseChatResponse(respBody)
		if err != nil {
			lastErr = err
			continue
		}
		return result
	}

	return errorResult(fmt.Sprintf("webhook failed after %d attempts: %v", attempts, lastErr))
}

// CheckMCP sends an MCP tool hook payload (before_execute / after_execute) to
// the webhook endpoint and enforces the strict MCP verdict contract supporting
// continue, block, and override (override_arguments / override_result), as well
// as legacy {pass, score, message} responses. Fails closed on transport or
// schema errors.
func (g *WebhookGuardrail) CheckMCP(ctx context.Context, payload MCPHookPayload) (*MCPVerdict, error) {
	if g.configErr != nil {
		return nil, g.configErr
	}
	if g.url == "" {
		return nil, errors.New("webhook requires URL")
	}
	if len(payload.Metadata) > 0 {
		payload.Metadata = models.ExportMetadata(credentials.WithoutCredentials(payload.Metadata))
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, fmt.Errorf("failed to marshal webhook payload: %w", err)
	}
	var lastErr error
	attempts := 1 + g.retry
	for i := 0; i < attempts; i++ {
		select {
		case <-ctx.Done():
			return nil, errors.New("webhook check cancelled")
		default:
		}
		respBody, err := g.doRequest(ctx, body)
		if err != nil {
			lastErr = err
			continue
		}
		verdict, err := parseMCPVerdict(respBody)
		if err != nil {
			lastErr = err
			continue
		}
		return verdict, nil
	}
	return nil, fmt.Errorf("webhook failed after %d attempts: %w", attempts, lastErr)
}

// doRequest makes one webhook HTTP call. A failure that could carry where the
// gateway connected (the URL, a dial, DNS or proxy address) is reported
// through guardrails.CallError, which names neither: the message reaches the
// org whose request is checked.
func (g *WebhookGuardrail) doRequest(ctx context.Context, body []byte) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, g.method, g.url, bytes.NewReader(body))
	if err != nil {
		return nil, guardrails.CallError(g.name, err)
	}

	req.Header.Set("Content-Type", "application/json")
	for k, v := range g.headers {
		req.Header.Set(k, v)
	}

	resp, err := g.client.Do(req)
	if err != nil {
		return nil, guardrails.CallError(g.name, err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("webhook returned status %d", resp.StatusCode)
	}

	respBody, err := guardrails.ReadResponseBody(resp.Body)
	if err != nil {
		return nil, fmt.Errorf("failed to read webhook response: %w", guardrails.CallError(g.name, err))
	}
	return respBody, nil
}

func parseChatResponse(respBody []byte) (*guardrails.CheckResult, error) {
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
	details := wr.Details
	if wr.Action != "" {
		merged := make(map[string]interface{}, len(details)+3)
		for k, v := range details {
			merged[k] = v
		}
		merged["action"] = wr.Action
		if isNonNullJSON(wr.OverrideArguments) {
			merged["override_arguments"] = json.RawMessage(append([]byte(nil), bytes.TrimSpace(wr.OverrideArguments)...))
		}
		if isNonNullJSON(wr.OverrideResult) {
			merged["override_result"] = json.RawMessage(append([]byte(nil), bytes.TrimSpace(wr.OverrideResult)...))
		}
		details = merged
	}
	return &guardrails.CheckResult{
		RealtimeErr: unavailable,
		Pass:        wr.Pass,
		Score:       wr.Score,
		Message:     wr.Message,
		Details:     details,
	}, nil
}

var legacyProtectedKeys = []string{"pass", "score", "message", "details"}
var mcpProtectedKeys = []string{
	"pass", "score", "message", "details",
	"action", "override_arguments", "override_result",
}

func decodeExactObject(body []byte, protectedKeys []string) (map[string]json.RawMessage, error) {
	decoder := json.NewDecoder(bytes.NewReader(body))
	start, err := decoder.Token()
	if err != nil || start != json.Delim('{') {
		return nil, errors.New("webhook verdict must be an object")
	}
	fields := make(map[string]json.RawMessage)
	for decoder.More() {
		token, err := decoder.Token()
		if err != nil {
			return nil, err
		}
		key, ok := token.(string)
		if !ok {
			return nil, errors.New("invalid webhook verdict key")
		}
		for _, protected := range protectedKeys {
			if strings.EqualFold(key, protected) && key != protected {
				return nil, errors.New("webhook verdict has a protected key alias")
			}
		}
		if _, exists := fields[key]; exists {
			return nil, errors.New("webhook verdict has a duplicate key")
		}
		var value json.RawMessage
		if err := decoder.Decode(&value); err != nil {
			return nil, err
		}
		fields[key] = value
	}
	if _, err := decoder.Token(); err != nil {
		return nil, err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, errors.New("webhook verdict has trailing data")
	}
	return fields, nil
}

func parseExactScore(fields map[string]json.RawMessage) (float64, error) {
	raw, present := fields["score"]
	if !present {
		return 0, nil
	}
	var value *float64
	if json.Unmarshal(raw, &value) != nil || value == nil || math.IsNaN(*value) || math.IsInf(*value, 0) || *value < 0 || *value > 1 {
		return 0, errors.New("webhook returned an invalid score")
	}
	return *value, nil
}

// exactVerdict accepts one JSON object with unique, exact-case protected keys
// for the chat/realtime guardrail path. Legacy chat webhooks carrying boolean
// "pass" retain backwards compatibility with arbitrary extra keys.
func exactVerdict(body []byte) (bool, float64, error) {
	fields, err := decodeExactObject(body, legacyProtectedKeys)
	if err != nil {
		return false, 0, err
	}
	var passVal bool
	if rawPass, hasPass := fields["pass"]; hasPass {
		var pass *bool
		if json.Unmarshal(rawPass, &pass) != nil || pass == nil {
			return false, 0, errors.New("webhook did not return a boolean pass verdict")
		}
		passVal = *pass
	} else if rawAction, hasAction := fields["action"]; hasAction {
		var actionStr *string
		if json.Unmarshal(rawAction, &actionStr) != nil || actionStr == nil {
			return false, 0, errors.New("webhook action must be a string")
		}
		passVal, err = validateMCPAction(*actionStr, fields["override_arguments"], fields["override_result"])
		if err != nil {
			return false, 0, err
		}
	} else {
		return false, 0, errors.New("webhook did not return a boolean pass verdict")
	}
	score, err := parseExactScore(fields)
	if err != nil {
		return false, 0, err
	}
	return passVal, score, nil
}

// parseMCPVerdict strictly validates an MCP webhook response (continue, block,
// override, or legacy {pass, score, message}).
func parseMCPVerdict(body []byte) (*MCPVerdict, error) {
	fields, err := decodeExactObject(body, mcpProtectedKeys)
	if err != nil {
		return nil, err
	}
	score, err := parseExactScore(fields)
	if err != nil {
		return nil, err
	}

	var passVal bool
	var action string
	if rawAction, hasAction := fields["action"]; hasAction {
		var actionStr *string
		if json.Unmarshal(rawAction, &actionStr) != nil || actionStr == nil {
			return nil, errors.New("webhook action must be a string")
		}
		passVal, err = validateMCPAction(*actionStr, fields["override_arguments"], fields["override_result"])
		if err != nil {
			return nil, err
		}
		action = *actionStr
		if rawPass, hasPass := fields["pass"]; hasPass {
			var p *bool
			if json.Unmarshal(rawPass, &p) != nil || p == nil {
				return nil, errors.New("webhook did not return a boolean pass verdict")
			}
			if *p != passVal {
				return nil, errors.New("webhook action conflicts with pass verdict")
			}
		}
	} else {
		rawPass, hasPass := fields["pass"]
		if !hasPass {
			return nil, errors.New("webhook requires a boolean pass or explicit action")
		}
		var pass *bool
		if json.Unmarshal(rawPass, &pass) != nil || pass == nil {
			return nil, errors.New("webhook did not return a boolean pass verdict")
		}
		passVal = *pass
		if passVal {
			action = ActionContinue
		} else {
			action = ActionBlock
		}
	}

	var message string
	if rawMsg, ok := fields["message"]; ok && isNonNullJSON(rawMsg) {
		_ = json.Unmarshal(rawMsg, &message)
	}
	var details map[string]interface{}
	if rawDet, ok := fields["details"]; ok && isNonNullJSON(rawDet) {
		_ = json.Unmarshal(rawDet, &details)
	}
	verdict := &MCPVerdict{
		Action:  action,
		Pass:    passVal,
		Score:   score,
		Message: message,
		Details: details,
	}
	if action == ActionOverride {
		if rawArgs, ok := fields["override_arguments"]; ok && isNonNullJSON(rawArgs) {
			verdict.OverrideArguments = append(json.RawMessage(nil), bytes.TrimSpace(rawArgs)...)
		}
		if rawRes, ok := fields["override_result"]; ok && isNonNullJSON(rawRes) {
			verdict.OverrideResult = append(json.RawMessage(nil), bytes.TrimSpace(rawRes)...)
		}
	}
	return verdict, nil
}

// webhookIdentityKeys are the only entries the gateway writes into a
// request's metadata that a webhook receives: the organization and the key
// the request came in on. Callers cannot set either (auth_ and org_ keys are
// refused from caller metadata), so a receiver can rely on them.
var webhookIdentityKeys = []string{"org_id", "auth_key_id"}

// webhookMetadata is the metadata a webhook receives: the entries named by
// callerKeys, the caller's own dimensions, and webhookIdentityKeys.
func webhookMetadata(md map[string]string, callerKeys []string) map[string]string {
	if len(md) == 0 {
		return nil
	}
	picked := make(map[string]string, len(callerKeys)+len(webhookIdentityKeys))
	for _, keys := range [][]string{callerKeys, webhookIdentityKeys} {
		for _, k := range keys {
			if v, ok := md[k]; ok {
				picked[k] = v
			}
		}
	}
	return models.ExportMetadata(credentials.WithoutCredentials(picked))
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
