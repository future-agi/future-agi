package secrets

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type secretDetector struct {
	secretType string
	pattern    *regexp.Regexp
}

// SecretsGuardrail detects credentials and secrets in messages.
type SecretsGuardrail struct {
	detectors  []secretDetector
	maxSecrets int
	configErr  error
}

// New creates a SecretsGuardrail from rule config.
func New(cfg map[string]interface{}) *SecretsGuardrail {
	g := &SecretsGuardrail{
		maxSecrets: 1,
		configErr:  validateConfig(cfg),
	}

	if cfg != nil {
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

// InspectsNativeRequest implements guardrails.NativeRequestInspector so native
// pass-through requests are scanned using their full inspection projection.
func (g *SecretsGuardrail) InspectsNativeRequest() bool { return true }

// Check scans messages for secrets.
func (g *SecretsGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	text := extractAllText(ctx, input)
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}

	var detections []secretMatch
	for _, d := range g.detectors {
		matches := d.pattern.FindAllString(text, -1)
		seenMatch := make(map[string]struct{}, len(matches))
		for _, m := range matches {
			if _, dup := seenMatch[m]; dup {
				continue
			}
			seenMatch[m] = struct{}{}
			detections = append(detections, secretMatch{
				SecretType: d.secretType,
				Redacted:   redact(m),
			})
		}
	}

	if len(detections) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	score := math.Min(1.0, float64(len(detections))/float64(g.maxSecrets))

	types := uniqueTypes(detections)
	msg := fmt.Sprintf("Secrets detected: %s (%d found)", strings.Join(types, ", "), len(detections))

	detailList := make([]interface{}, len(detections))
	for i, d := range detections {
		detailList[i] = map[string]interface{}{
			"type":     d.SecretType,
			"redacted": d.Redacted,
		}
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   score,
		Message: msg,
		Details: map[string]interface{}{
			"secrets_found": len(detections),
			"detections":    detailList,
		},
	}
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
	all := defaultPatterns()
	var detectors []secretDetector
	for secretType, pattern := range all {
		if enabled != nil && !enabled[secretType] {
			continue
		}
		detectors = append(detectors, secretDetector{
			secretType: secretType,
			pattern:    regexp.MustCompile(pattern),
		})
	}
	sort.Slice(detectors, func(i, j int) bool {
		return detectors[i].secretType < detectors[j].secretType
	})
	return detectors
}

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
		"private_key":       `-----BEGIN\s+(?:RSA|EC|DSA|OPENSSH|PGP)?\s*PRIVATE\s+KEY-----`,
		"connection_string": `(?:mongodb|postgres|postgresql|mysql|redis|amqp)://[^\s]+:[^\s@]+@[^\s]+`,
		"jwt":               `\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b`,
		"password_assign":   `(?i)(?:password|passwd|pwd|secret)\s*[=:]\s*[^\s,;]{8,}`,
	}
}

func extractAllText(ctx context.Context, input *guardrails.CheckInput) string {
	var parts []string
	if input.Request != nil {
		for i := range input.Request.Messages {
			appendMessageText(ctx, &parts, &input.Request.Messages[i])
		}
		for _, t := range input.Request.Tools {
			if t.Function.Name != "" {
				parts = append(parts, t.Function.Name)
			}
			if t.Function.Description != "" {
				parts = append(parts, t.Function.Description)
			}
			if len(t.Function.Parameters) > 0 {
				appendTextOrJSONStrings(&parts, string(t.Function.Parameters))
			}
		}
		if len(input.Request.Stop) > 0 {
			appendTextOrJSONStrings(&parts, string(input.Request.Stop))
		}
		if input.Request.ResponseFormat != nil && len(input.Request.ResponseFormat.JSONSchema) > 0 {
			appendTextOrJSONStrings(&parts, string(input.Request.ResponseFormat.JSONSchema))
		}
		if len(input.Request.Extra) > 0 {
			keys := make([]string, 0, len(input.Request.Extra))
			for k := range input.Request.Extra {
				keys = append(keys, k)
			}
			sort.Strings(keys)
			for _, k := range keys {
				appendTextOrJSONStrings(&parts, string(input.Request.Extra[k]))
			}
		}
	}
	if input.Response != nil {
		for i := range input.Response.Choices {
			appendMessageText(ctx, &parts, &input.Response.Choices[i].Message)
		}
	}
	return strings.Join(parts, " ")
}

func appendMessageText(ctx context.Context, parts *[]string, m *models.Message) {
	appendContentText(parts, m.Content)
	if m.Name != "" {
		*parts = append(*parts, m.Name)
	}
	for _, tc := range m.ToolCalls {
		if tc.Function.Name != "" {
			*parts = append(*parts, tc.Function.Name)
		}
		// Tool call arguments share the context-bounded, depth-capped parse
		// (guardrails.ArgumentsText).
		if args := guardrails.ArgumentsText(ctx, tc.Function.Arguments); args != "" {
			*parts = append(*parts, args)
		}
	}
}

func appendContentText(parts *[]string, raw json.RawMessage) {
	if len(raw) == 0 {
		return
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		appendTextOrJSONStrings(parts, s)
		return
	}
	var contentParts []map[string]json.RawMessage
	if err := json.Unmarshal(raw, &contentParts); err != nil {
		return
	}
	for _, p := range contentParts {
		var partType string
		_ = json.Unmarshal(p["type"], &partType)
		switch partType {
		case "text":
			var text string
			if err := json.Unmarshal(p["text"], &text); err == nil && text != "" {
				appendTextOrJSONStrings(parts, text)
			}
		case "image_url":
			rawURL := p["image_url"]
			if len(rawURL) == 0 {
				continue
			}
			var urlStr string
			if err := json.Unmarshal(rawURL, &urlStr); err == nil {
				if urlStr != "" {
					*parts = append(*parts, urlStr)
				}
				continue
			}
			var imgObj struct {
				URL string `json:"url"`
			}
			if err := json.Unmarshal(rawURL, &imgObj); err == nil && imgObj.URL != "" {
				*parts = append(*parts, imgObj.URL)
			}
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
