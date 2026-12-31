package language

import (
	"context"
	"fmt"
	"regexp"
	"strings"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// LanguageGuardrail detects language mismatches and blocks non-allowed languages.
type LanguageGuardrail struct {
	allowedScripts []string // e.g., ["latin", "common"]
	configErr      error
}

// New creates a LanguageGuardrail from rule config.
func New(cfg map[string]interface{}) *LanguageGuardrail {
	g := &LanguageGuardrail{configErr: validateConfig(cfg)}
	if cfg != nil {
		if v, ok := cfg["allowed_scripts"]; ok {
			if list, ok := v.([]interface{}); ok {
				for _, item := range list {
					if s, ok := item.(string); ok {
						g.allowedScripts = append(g.allowedScripts, strings.ToLower(s))
					}
				}
			}
		}
	}
	return g
}

// ValidateConfig reports constructor-time selector shape errors for selected
// policies. Empty or omitted scripts intentionally mean no restriction; legacy
// Check and the constructor's lowercase normalization are unchanged.
func (g *LanguageGuardrail) ValidateConfig() error { return g.configErr }

func validateConfig(cfg map[string]interface{}) error {
	value, present := cfg["allowed_scripts"]
	if !present {
		return nil
	}
	list, ok := value.([]interface{})
	if !ok {
		return fmt.Errorf("language-detection allowed_scripts must be an array of strings")
	}
	for _, item := range list {
		if _, ok := item.(string); !ok {
			return fmt.Errorf("language-detection allowed_scripts must contain only strings")
		}
	}
	return nil
}

func (g *LanguageGuardrail) Name() string            { return "language-detection" }
func (g *LanguageGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *LanguageGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *LanguageGuardrail) ComputesOnly() bool { return true }

// ChecksRequestTextOnly marks that Check reads only request messages.
func (g *LanguageGuardrail) ChecksRequestTextOnly() {}

// Check detects non-Latin/non-allowed scripts that might indicate language mismatch attacks.
func (g *LanguageGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil || input.Request == nil || len(g.allowedScripts) == 0 {
		return &guardrails.CheckResult{Pass: true}
	}

	text := extractUserText(input)
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}

	// Detect script distribution.
	scripts := detectScripts(text)
	var disallowed []string
	allowed := make(map[string]bool)
	for _, s := range g.allowedScripts {
		allowed[s] = true
	}

	for script, count := range scripts {
		if !allowed[script] && count > 5 {
			disallowed = append(disallowed, fmt.Sprintf("%s(%d)", script, count))
		}
	}

	if len(disallowed) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: fmt.Sprintf("Non-allowed scripts detected: %s", strings.Join(disallowed, ", ")),
		Details: map[string]interface{}{
			"scripts": scripts,
		},
	}
}

// detectScripts counts Unicode script categories in text.
func detectScripts(text string) map[string]int {
	scripts := make(map[string]int)
	for _, r := range text {
		if unicode.IsSpace(r) || unicode.IsPunct(r) || unicode.IsDigit(r) {
			continue
		}
		switch {
		case unicode.Is(unicode.Latin, r):
			scripts["latin"]++
		case unicode.Is(unicode.Cyrillic, r):
			scripts["cyrillic"]++
		case unicode.Is(unicode.Arabic, r):
			scripts["arabic"]++
		case unicode.Is(unicode.Han, r):
			scripts["han"]++
		case unicode.Is(unicode.Hiragana, r) || unicode.Is(unicode.Katakana, r):
			scripts["japanese"]++
		case unicode.Is(unicode.Hangul, r):
			scripts["korean"]++
		case unicode.Is(unicode.Devanagari, r):
			scripts["devanagari"]++
		case unicode.Is(unicode.Greek, r):
			scripts["greek"]++
		case unicode.Is(unicode.Hebrew, r):
			scripts["hebrew"]++
		case unicode.Is(unicode.Thai, r):
			scripts["thai"]++
		default:
			scripts["other"]++
		}
	}
	return scripts
}

// homoglyphPatterns detects Cyrillic/Greek characters that look like Latin (homoglyph attacks).
var homoglyphPattern = regexp.MustCompile(`[\x{0410}-\x{044F}\x{0391}-\x{03C9}]`)

// DetectHomoglyphs checks for mixed scripts that might be homoglyph attacks.
func DetectHomoglyphs(text string) bool {
	hasLatin := false
	hasLookalike := false
	for _, r := range text {
		if unicode.Is(unicode.Latin, r) {
			hasLatin = true
		}
		if unicode.Is(unicode.Cyrillic, r) || unicode.Is(unicode.Greek, r) {
			hasLookalike = true
		}
	}
	return hasLatin && hasLookalike
}

func extractUserText(input *guardrails.CheckInput) string {
	var parts []string
	for _, m := range input.Request.Messages {
		if m.Role != "user" || m.Option {
			continue
		}
		if t, ok := guardrails.ContentText(m.Content); ok {
			parts = append(parts, t)
		}
	}
	return strings.Join(parts, " ")
}
