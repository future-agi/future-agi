package validation

import (
	"context"
	"fmt"
	"log/slog"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// ValidationGuardrail enforces structural rules: regex patterns, length limits.
type ValidationGuardrail struct {
	denyPatterns    []*regexp.Regexp
	requirePatterns []*regexp.Regexp
	maxMsgLen       int
	maxTotalLen     int
	minMsgLen       int
	readinessErr    error
	configErr       error // selected-only length validation; regex uses readinessErr
}

// New creates a ValidationGuardrail from rule config.
func New(cfg map[string]interface{}) *ValidationGuardrail {
	g := &ValidationGuardrail{configErr: validateLengthConfig(cfg)}

	if cfg == nil {
		return g
	}

	// Legacy HTTP checks skip invalid patterns. Realtime must not admit a
	// blocking session when any configured pattern would be silently skipped.
	for _, key := range []string{"deny_patterns", "require_patterns"} {
		value, exists := cfg[key]
		if !exists {
			continue
		}
		patterns, ok := value.([]interface{})
		if !ok {
			g.readinessErr = fmt.Errorf("%s must be a list of patterns", key)
			continue
		}
		for _, value := range patterns {
			pattern, ok := value.(string)
			if !ok {
				g.readinessErr = fmt.Errorf("%s contains a non-string pattern", key)
				continue
			}
			if _, err := regexp.Compile(pattern); err != nil {
				g.readinessErr = fmt.Errorf("%s contains an invalid pattern", key)
			}
		}
	}

	// Parse deny patterns.
	if v, ok := cfg["deny_patterns"]; ok {
		if list, ok := v.([]interface{}); ok {
			for _, item := range list {
				if s, ok := item.(string); ok {
					re, err := regexp.Compile(s)
					if err != nil {
						slog.Warn("invalid deny pattern, skipping")
						continue
					}
					g.denyPatterns = append(g.denyPatterns, re)
				}
			}
		}
	}

	// Parse require patterns.
	if v, ok := cfg["require_patterns"]; ok {
		if list, ok := v.([]interface{}); ok {
			for _, item := range list {
				if s, ok := item.(string); ok {
					re, err := regexp.Compile(s)
					if err != nil {
						slog.Warn("invalid require pattern, skipping")
						continue
					}
					g.requirePatterns = append(g.requirePatterns, re)
				}
			}
		}
	}

	g.maxMsgLen = parseIntConfig(cfg, "max_message_length")
	g.maxTotalLen = parseIntConfig(cfg, "max_total_length")
	g.minMsgLen = parseIntConfig(cfg, "min_message_length")

	return g
}

func (g *ValidationGuardrail) Name() string            { return "input-validation" }
func (g *ValidationGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *ValidationGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *ValidationGuardrail) ComputesOnly() bool { return true }

// JudgesShape marks the check as one that judges the answer's shape: its
// length limits and the patterns the whole text must match are structural
// rules (guardrails.ShapeCheck), so they do not apply to a model's refusal.
// Its deny patterns judge what the text says and read the refusal
// (guardrails.CheckInput.Refusals).
func (g *ValidationGuardrail) JudgesShape() bool { return true }

// RealtimeReady reports configuration that legacy HTTP checks would skip.
func (g *ValidationGuardrail) RealtimeReady() error { return g.readinessErr }

// ValidateConfig reports errors captured from the original constructor input.
// Selected policies opt in; Check and RealtimeReady retain their legacy scope.
// Reuse the existing regex readiness state rather than a separate regex parser.
func (g *ValidationGuardrail) ValidateConfig() error {
	if g.readinessErr != nil {
		return g.readinessErr
	}
	return g.configErr
}

func validateLengthConfig(cfg map[string]interface{}) error {
	for _, key := range []string{"min_message_length", "max_message_length", "max_total_length"} {
		value, present := cfg[key]
		if !present {
			continue
		}
		valid := false
		switch n := value.(type) {
		case int:
			valid = n >= 0
		case float64:
			// The exclusive power-of-two bound avoids rounding MaxInt up and
			// matches the constructor's int conversion. Zero disables a limit.
			valid = n >= 0 && n < math.Ldexp(1, strconv.IntSize-1) && math.Trunc(n) == n
		}
		if !valid {
			return fmt.Errorf("input-validation %s must be a nonnegative integer within the supported range", key)
		}
	}
	min := parseIntConfig(cfg, "min_message_length")
	for _, key := range []string{"max_message_length", "max_total_length"} {
		if max := parseIntConfig(cfg, key); max > 0 && min > max {
			return fmt.Errorf("input-validation min_message_length must not exceed enabled %s", key)
		}
	}
	return nil
}

// Check validates messages against configured rules.
func (g *ValidationGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	// The length rules count each message's content, as they always did;
	// the patterns read the arguments of the request's tool calls too
	// (patternText), where a value a deny pattern names is as much the
	// request's text as a message is.
	texts, options := extractAllTexts(input)
	combined := patternText(ctx, input, texts)
	noText := len(texts) == 0 && combined == ""
	if noText && len(input.Refusals) == 0 && len(options) == 0 {
		return &guardrails.CheckResult{Pass: true}
	}

	var violations []string

	// Check per-message length.
	if g.maxMsgLen > 0 {
		for i, t := range texts {
			if len(t) > g.maxMsgLen {
				violations = append(violations, fmt.Sprintf("message %d exceeds max length (%d > %d)", i, len(t), g.maxMsgLen))
			}
		}
	}

	// Check min message length.
	if g.minMsgLen > 0 {
		for i, t := range texts {
			if len(t) < g.minMsgLen {
				violations = append(violations, fmt.Sprintf("message %d below min length (%d < %d)", i, len(t), g.minMsgLen))
			}
		}
	}

	// Check total length.
	if g.maxTotalLen > 0 {
		total := 0
		for _, t := range texts {
			total += len(t)
		}
		if total > g.maxTotalLen {
			violations = append(violations, fmt.Sprintf("total length exceeds max (%d > %d)", total, g.maxTotalLen))
		}
	}

	// Check deny patterns. They judge what the text says, so they also read
	// a model's refusal, which the shape rules (lengths, require patterns)
	// do not (guardrails.CheckInput.Refusals).
	// The texts of a call's options (models.Message.Option) are read for them too, and
	// for no other rule, and so is each message of an answer that has several
	// (models.Choice.MessageTexts).
	var messages []string
	if input.Response != nil {
		for _, c := range input.Response.Choices {
			messages = append(messages, c.MessageTexts...)
		}
	}
	denyText := combined
	if len(input.Refusals)+len(options)+len(messages) > 0 {
		denyText = strings.Join(slices.Concat([]string{combined}, options, input.Refusals, messages), "\n")
	}
	for _, re := range g.denyPatterns {
		if re.MatchString(denyText) {
			violations = append(violations, fmt.Sprintf("matched deny pattern: %s", re.String()))
		}
	}

	// Check require patterns (not on a refusal alone: they judge the
	// answer's shape).
	for _, re := range g.requirePatterns {
		if !noText && !re.MatchString(combined) {
			violations = append(violations, fmt.Sprintf("failed require pattern: %s", re.String()))
		}
	}

	if len(violations) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: fmt.Sprintf("Validation failed: %s", strings.Join(violations, "; ")),
		Details: map[string]interface{}{
			"violations":      violations,
			"violation_count": len(violations),
		},
	}
}

// patternText is the text the deny and require patterns read: texts (each
// message's content, extractAllTexts), then the arguments of each tool call
// the request's messages make (guardrails.ArgumentsText), one per line.
func patternText(ctx context.Context, input *guardrails.CheckInput, texts []string) string {
	lines := texts
	if input.Request != nil {
		for i := range input.Request.Messages {
			for _, call := range input.Request.Messages[i].FunctionCalls() {
				if args := guardrails.ArgumentsText(ctx, call.Arguments); args != "" {
					if len(lines) == len(texts) {
						lines = append([]string(nil), texts...)
					}
					lines = append(lines, args)
				}
			}
		}
	}
	return strings.Join(lines, "\n")
}

// extractAllTexts is the text of each message, and apart from them those of a call's
// options.
func extractAllTexts(input *guardrails.CheckInput) (texts, options []string) {
	if input.Request != nil {
		for _, m := range input.Request.Messages {
			if t, ok := guardrails.ContentText(m.Content); ok && m.Option {
				options = append(options, t)
			} else if ok {
				texts = append(texts, t)
			}
		}
	}
	if input.Response != nil {
		for _, c := range input.Response.Choices {
			if t, ok := guardrails.ContentText(c.Message.Content); ok {
				texts = append(texts, t)
			}
		}
	}
	return texts, options
}

func parseIntConfig(cfg map[string]interface{}, key string) int {
	if v, ok := cfg[key]; ok {
		switch n := v.(type) {
		case int:
			return n
		case float64:
			return int(n)
		}
	}
	return 0
}
