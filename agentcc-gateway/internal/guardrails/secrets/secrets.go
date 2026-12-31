package secrets

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type secretDetector struct {
	secretType string
	pattern    *regexp.Regexp
	needs      []string // see patternNeeds
}

// canMatch says whether text can hold a match, without running the pattern:
// almost no text can, and a pattern costs far more than the search. A detector
// with no known piece always runs its pattern.
func (d *secretDetector) canMatch(text string) bool {
	return len(d.needs) == 0 || slices.ContainsFunc(d.needs, func(need string) bool { return strings.Contains(text, need) })
}

// SecretsGuardrail detects credentials and secrets in messages.
type SecretsGuardrail struct {
	detectors   []secretDetector
	remediation Remediation
	maxSecrets  int
	configErr   error
}

// New creates a SecretsGuardrail from rule config.
func New(cfg map[string]interface{}) *SecretsGuardrail {
	g := &SecretsGuardrail{
		remediation: RemediationBlock,
		maxSecrets:  1,
		configErr:   validateConfig(cfg),
	}

	if cfg != nil {
		if v, ok := cfg["remediation"].(string); ok {
			g.remediation = parseRemediation(v)
		}
		if v, ok := cfg["max_secrets"]; ok {
			switch n := v.(type) {
			case int:
				g.maxSecrets = n
			case float64:
				g.maxSecrets = int(n)
			}
		}
	}
	if g.maxSecrets <= 0 {
		g.maxSecrets = 1
	}

	// Parse enabled types.
	var enabledSet map[string]bool
	if cfg != nil {
		if v, ok := cfg["types"]; ok {
			if list, ok := v.([]interface{}); ok && len(list) > 0 {
				enabledSet = make(map[string]bool, len(list))
				for _, item := range list {
					if s, ok := item.(string); ok {
						enabledSet[s] = true
					}
				}
			}
		}
	}

	g.detectors = buildDetectors(enabledSet)
	return g
}

// ValidateConfig reports constructor-time selector errors for selected policies,
// without changing legacy Check behavior or retaining mutable caller config.
func (g *SecretsGuardrail) ValidateConfig() error { return g.configErr }

func validateConfig(cfg map[string]interface{}) error {
	value, present := cfg["types"]
	if !present {
		return nil
	}
	list, ok := value.([]interface{})
	if !ok {
		return fmt.Errorf("secret-detection types must be an array of supported detector names")
	}
	catalog := defaultPatterns()
	for _, item := range list {
		name, ok := item.(string)
		if !ok {
			return fmt.Errorf("secret-detection types must contain only supported detector names")
		}
		if _, supported := catalog[name]; !supported {
			return fmt.Errorf("secret-detection types contains an unsupported detector name")
		}
	}
	return nil
}

func (g *SecretsGuardrail) Name() string            { return "secret-detection" }
func (g *SecretsGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ComputesOnly marks that Check only computes.
func (g *SecretsGuardrail) ComputesOnly() bool { return true }

// ChecksMessageTexts marks that Check also reads each message of an answer by itself.
func (g *SecretsGuardrail) ChecksMessageTexts() {}

// MutatesInput tells the dynamic scheduler to run remediation before parallel
// readers and publish only a completed check's private copy.
func (g *SecretsGuardrail) MutatesInput() bool { return g.remediation != RemediationBlock }

// Check scans messages for secrets and optionally remediates matched spans on input.
func (g *SecretsGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if err := ctx.Err(); err != nil {
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: fmt.Sprintf("secrets check interrupted: %v", err),
			Err:     err,
		}
	}
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	rem := g.effectiveRemediation(input)
	var detections []secretMatch
	var places []placeMatch
	unread, unwritten := false, false
	// Post-stage checks inspect both sides without changing an already sent request.
	if rem != RemediationBlock && input.Request != nil && input.Response == nil {
		detections = g.remediateRequestMessages(ctx, input.Request.Messages, rem)
		escaped := g.escapedMatches(ctx, input.Request.Messages, rem)
		unwritten = len(escaped) > 0
		detections = append(detections, escaped...)
		if !input.MessagesOnly && ctx.Err() == nil {
			if input.Settled != nil {
				settled := g.result(detections)
				settled.Unread, settled.Unwritten = true, unwritten
				input.Settled(settled)
			}
			places, unread = g.rewriteDefinitions(ctx, input, rem)
			sent := slices.ContainsFunc(places, func(p placeMatch) bool { return p.sent })
			unwritten = unwritten || sent
			if sent && len(detections) == 0 && input.Action == guardrails.ActionBlock {
				// block refuses what it refuses without a remediation: what is
				// rewritten by now is no longer in the request, what is sent is.
				detections, _ = g.readAll(ctx, input, rem) // an ended ctx is reported below
			}
		}
		if err := ctx.Err(); err != nil {
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: fmt.Sprintf("secrets check interrupted: %v", err),
				Err:     err,
			}
		}
	} else {
		var err error
		if detections, err = g.readAll(ctx, input, rem); err != nil {
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: fmt.Sprintf("secrets check interrupted: %v", err),
				Err:     err,
			}
		}
		if input.Response != nil && input.RewriteResponse && rem != RemediationBlock {
			for i := range input.Response.Choices {
				choice := &input.Response.Choices[i]
				beforeMessage, _ := json.Marshal(choice.Message)
				updated, _, changed := g.remediateMessageContent(ctx, choice.Message.Content, rem)
				if changed {
					choice.Message.Content = updated
					choice.Logprobs = nil
				}
				guardrails.RewriteCallArguments(ctx, &choice.Message, func(text string, again bool) string {
					found := g.detectSpans(ctx.Done(), text, rem)
					if !again {
						detections = append(detections, found...)
					}
					return applySpanReplacements(text, found)
				})
				if refusal := choice.Message.Refusal; refusal != nil && *refusal != "" {
					found := g.detectSpans(ctx.Done(), *refusal, rem)
					if len(found) > 0 {
						updated := applySpanReplacements(*refusal, found)
						choice.Message.Refusal = &updated
					}
				}
				afterMessage, _ := json.Marshal(choice.Message)
				if string(beforeMessage) != string(afterMessage) {
					choice.Logprobs = nil
				}
			}
		}
	}

	cr := g.result(detections)
	if len(places) > 0 {
		cr.Places = g.placesResult(places)
	}
	cr.Unread, cr.Unwritten = unread, unwritten
	return cr
}

// readAll finds the secrets in all that a check without a remediation reads of
// input, each once, and changes nothing. It fails when ctx ends first.
func (g *SecretsGuardrail) readAll(ctx context.Context, input *guardrails.CheckInput, rem Remediation) (detections []secretMatch, err error) {
	seenMatch := make(map[string]struct{})
	search := func(text string) error {
		if ctx.Err() != nil || text == "" {
			return ctx.Err()
		}
		rawDetections := g.detectSpans(ctx.Done(), text, rem)
		if err := ctx.Err(); err != nil {
			return err
		}
		for _, d := range rawDetections {
			key := d.SecretType + "\x00" + text[d.Start:d.End]
			if _, dup := seenMatch[key]; dup {
				continue
			}
			seenMatch[key] = struct{}{}
			detections = append(detections, d)
		}
		return nil
	}
	err = search(extractAllText(ctx, input))
	if size := entryBytes(input); err == nil && size > 0 {
		reader, done := halfTime(ctx)
		defer done()
		// What is found already counts: a rest that could take too long is not begun then.
		if len(detections) == 0 || reader.fits(size) {
			err = search(entryText(input))
		}
	}
	return detections, err
}

func redact(s string) string {
	if len(s) <= 8 {
		return "***"
	}
	return s[:4] + "..." + s[len(s)-4:]
}

type secretMatch struct {
	SecretType string
	Redacted   string
	Start      int
	End        int
}

func uniqueTypes(detections []secretMatch) []string {
	seen := make(map[string]bool)
	var types []string
	for _, d := range detections {
		if !seen[d.SecretType] {
			seen[d.SecretType] = true
			types = append(types, d.SecretType)
		}
	}
	return types
}

func buildDetectors(enabled map[string]bool) []secretDetector {
	var detectors []secretDetector
	needs := patternNeeds()
	for secretType, pattern := range defaultPatterns() {
		if enabled != nil && !enabled[secretType] {
			continue
		}
		detectors = append(detectors, secretDetector{
			secretType: secretType,
			pattern:    regexp.MustCompile(pattern),
			needs:      needs[secretType],
		})
	}
	sort.Slice(detectors, func(i, j int) bool {
		return detectors[i].secretType < detectors[j].secretType
	})
	return detectors
}

// defaultPatterns is the pattern of each type of secret. A test of the backend,
// which has a copy, reads this list as text: a name, and its pattern after it.
func defaultPatterns() map[string]string {
	return map[string]string{
		"aws_access_key": `\bAKIA[0-9A-Z]{16}\b`,
		"aws_secret_key": `(?i)(?:aws_secret_access_key|secret_key)\s*[=:]\s*[A-Za-z0-9/+=]{40}`,
		"github_token":   `\b(?:gh[psoartu]_|github_pat_)[A-Za-z0-9_]{36,}\b`,
		"gitlab_token":   `\bglpat\-[A-Za-z0-9\-]{20,}\b`,
		"slack_token":    `\bxox[bpsar]\-[A-Za-z0-9\-]+\b`,
		"stripe_key":     `\b[sp]k_(?:live|test)_[A-Za-z0-9]{20,}\b`,
		// Modern keys use a URL-safe alphabet; a trailing word boundary would
		// truncate a valid '-' suffix and leave part of the credential unmatched.
		"openai_key":        `\bsk-(?:(?:proj-|svcacct-)[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,}\b)`,
		"private_key":       `-----BEGIN\s+(?:(?:RSA|EC|DSA|OPENSSH|PGP|ENCRYPTED)\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----`,
		"connection_string": `(?:mongodb|postgres|postgresql|mysql|redis|amqp)://[^\s]+:[^\s@]+@[^\s]+`,
		"jwt":               `\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b`,
		"password_assign":   `(?i)(?:password|passwd|pwd|secret)\s*[=:]\s*[^\s,;]{8,}`,
	}
}

// patternNeeds is, for each pattern, the text that every match of it holds: at
// least one of these, letter for letter. A pattern without an entry is run on
// every text. TestDefaultPatterns_NoMatchWithoutANeed proves the lists.
func patternNeeds() map[string][]string {
	// A pattern that ignores case also matches letters beside a-z, such as the
	// long s and the Kelvin sign, so only its separators are certain.
	separators := []string{"=", ":"}
	return map[string][]string{
		"aws_access_key":    {"AKIA"},
		"aws_secret_key":    separators,
		"github_token":      {"ghp_", "ghs_", "gho_", "gha_", "ghr_", "ght_", "ghu_", "github_pat_"},
		"gitlab_token":      {"glpat-"},
		"slack_token":       {"xoxb-", "xoxp-", "xoxs-", "xoxa-", "xoxr-"},
		"stripe_key":        {"k_live_", "k_test_"},
		"openai_key":        {"sk-"},
		"private_key":       {"-----BEGIN"},
		"connection_string": {"://"},
		"jwt":               {"eyJ"},
		"password_assign":   separators,
	}
}

func extractAllText(ctx context.Context, input *guardrails.CheckInput) string {
	var parts []string
	if input.Request != nil {
		appendRequestText(ctx, &parts, input.Request)
	}
	if input.InspectionRequest != nil && input.InspectionRequest != input.Request {
		appendRequestText(ctx, &parts, input.InspectionRequest)
	}
	if input.Response != nil {
		for _, c := range input.Response.Choices {
			appendMessageText(&parts, c.Message)
		}
	}
	return strings.Join(parts, " ")
}

func appendRequestText(ctx context.Context, parts *[]string, req *models.ChatCompletionRequest) {
	// Each message's text, structured fields, and tool call arguments.
	for i := range req.Messages {
		if t, ok := guardrails.MessageText(ctx, &req.Messages[i]); ok {
			*parts = append(*parts, t)
		}
		appendMessageText(parts, req.Messages[i])
	}
	appendRequestFields(parts, req)
}

// appendRequestFields adds the text of the request's fields other than its
// messages: tool definitions, stop, the response format's schema and the
// fields the gateway passes on as they are.
func appendRequestFields(parts *[]string, req *models.ChatCompletionRequest) {
	for _, t := range req.Tools {
		appendFunctionText(parts, t.Function)
	}
	if len(req.Stop) > 0 {
		appendTextOrJSONStrings(parts, string(req.Stop))
	}
	// FormatBefore can go out too, when the provider refuses the other one.
	for _, format := range []*models.ResponseFormat{req.ResponseFormat, req.FormatBefore} {
		if format != nil && len(format.JSONSchema) > 0 {
			appendTextOrJSONStrings(parts, string(format.JSONSchema))
		}
	}
	if len(req.Extra) > 0 {
		keys := make([]string, 0, len(req.Extra))
		for k := range req.Extra {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			appendTextOrJSONStrings(parts, string(req.Extra[k]))
		}
	}
}

func requestsOf(input *guardrails.CheckInput) (requests []*models.ChatCompletionRequest) {
	if input.Request != nil {
		requests = append(requests, input.Request)
	}
	if input.InspectionRequest != nil && input.InspectionRequest != input.Request {
		requests = append(requests, input.InspectionRequest)
	}
	return requests
}

// entryBytes is the size of the tools entries that entryText reads.
func entryBytes(input *guardrails.CheckInput) (n int) {
	for _, req := range requestsOf(input) {
		for i := range req.Tools {
			n += len(req.Tools[i].Raw)
		}
	}
	return n
}

// entryText is what a provider can read in the tools entries beside the function: a custom
// tool, and an entry whose members are written in other letters.
func entryText(input *guardrails.CheckInput) string {
	var parts []string
	for _, req := range requestsOf(input) {
		var reader models.ToolReader
		for _, t := range req.Tools {
			readings, _ := reader.Read(t)
			for _, read := range readings { // a provider can read any of them
				if custom, ok := read.Custom(); ok {
					parts = append(parts, custom.Name, custom.Description)
					appendTextOrJSONStrings(&parts, string(custom.Format))
				}
				if len(readings) > 1 {
					appendFunctionText(&parts, read.Function)
				}
			}
		}
	}
	return strings.Join(parts, " ")
}

func appendFunctionText(parts *[]string, function models.ToolFunction) {
	if function.Name != "" {
		*parts = append(*parts, function.Name)
	}
	if function.Description != "" {
		*parts = append(*parts, function.Description)
	}
	if len(function.Parameters) > 0 {
		appendTextOrJSONStrings(parts, string(function.Parameters))
	}
}

func appendMessageText(parts *[]string, m models.Message) {
	appendContentText(parts, m.Content)
	if m.Name != "" {
		*parts = append(*parts, m.Name)
	}
	for _, call := range m.FunctionCalls() {
		if call.Name != "" {
			*parts = append(*parts, call.Name)
		}
		if call.Arguments != "" {
			appendTextOrJSONStrings(parts, call.Arguments)
		}
	}
}

func appendContentText(parts *[]string, raw json.RawMessage) {
	models.EachText(raw, func(text string) { appendTextOrJSONStrings(parts, text) })
	eachImageLink(raw, func(link string) { *parts = append(*parts, link) })
}

// eachImageLink gives f the link of each image in a message's content.
func eachImageLink(raw json.RawMessage, f func(link string)) {
	type imagePart struct {
		Type     string          `json:"type"`
		ImageURL json.RawMessage `json:"image_url"`
	}
	var images []imagePart
	switch trimmed := bytes.TrimSpace(raw); {
	case bytes.HasPrefix(trimmed, []byte("[")):
		_ = json.Unmarshal(trimmed, &images) // a part of another shape has no image
	case bytes.HasPrefix(trimmed, []byte("{")):
		images = make([]imagePart, 1)
		_ = json.Unmarshal(trimmed, &images[0])
	}
	for _, p := range images {
		if p.Type != "image_url" || len(p.ImageURL) == 0 {
			continue
		}
		var url string
		if json.Unmarshal(p.ImageURL, &url) != nil {
			var image struct {
				URL string `json:"url"`
			}
			_ = json.Unmarshal(p.ImageURL, &image)
			url = image.URL
		}
		if url != "" {
			f(url)
		}
	}
}

func appendTextOrJSONStrings(parts *[]string, s string) {
	trimmed := strings.TrimSpace(s)
	if trimmed == "" {
		return
	}
	*parts = append(*parts, s)
	if trimmed[0] == '{' || trimmed[0] == '[' || trimmed[0] == '"' {
		appendJSONTokenStrings(parts, trimmed)
	}
}

func appendJSONTokenStrings(parts *[]string, raw string) {
	dec := json.NewDecoder(strings.NewReader(raw))
	for {
		tok, err := dec.Token()
		if err != nil {
			return
		}
		if str, ok := tok.(string); ok && str != "" {
			*parts = append(*parts, str)
		}
	}
}
