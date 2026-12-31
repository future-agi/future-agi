package blocklist

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

type blocklistPattern struct {
	original string
	regex    *regexp.Regexp
}

// BlocklistGuardrail checks messages against configurable keywords/phrases and custom regex patterns.
type BlocklistGuardrail struct {
	patterns    []blocklistPattern
	wholeWord   bool
	maxMatches  int
	remediation Remediation
	configErr   error
}

// New creates a BlocklistGuardrail from rule config.
func New(cfg map[string]interface{}) *BlocklistGuardrail {
	g := &BlocklistGuardrail{
		maxMatches:  1,
		remediation: RemediationBlock,
		configErr:   validateConfig(cfg),
	}

	if cfg != nil {
		if v, ok := cfg["remediation"].(string); ok {
			g.remediation = parseRemediation(v)
		}
		if v, ok := cfg["whole_word"].(bool); ok {
			g.wholeWord = v
		}
		if v, ok := cfg["max_matches"]; ok {
			switch n := v.(type) {
			case int:
				g.maxMatches = n
			case float64:
				g.maxMatches = int(n)
			}
		}
		if v, ok := cfg["words"]; ok {
			if list, ok := v.([]interface{}); ok {
				for _, item := range list {
					if s, ok := item.(string); ok && s != "" {
						p := compilePattern(s, g.wholeWord)
						if p.regex != nil {
							g.patterns = append(g.patterns, p)
						}
					}
				}
			}
		}
		if v, ok := cfg["patterns"]; ok {
			if list, ok := v.([]interface{}); ok {
				for _, item := range list {
					if s, ok := item.(string); ok && s != "" {
						p := compileRegexPattern(s)
						if p.regex != nil {
							g.patterns = append(g.patterns, p)
						}
					}
				}
			}
		}
	}

	if g.maxMatches <= 0 {
		g.maxMatches = 1
	}

	return g
}

// ValidateConfig reports whether the original construction config is usable for
// a selected policy. Validation is opt-in: legacy org/static callers of New and
// Check retain their existing behavior. Capture the error at construction so a
// later caller mutation cannot validate a checker built from different data.
func (g *BlocklistGuardrail) ValidateConfig() error { return g.configErr }

func validateConfig(cfg map[string]interface{}) error {
	_, hasWords := cfg["words"]
	_, hasPatterns := cfg["patterns"]
	if !hasPatterns {
		words, ok := cfg["words"].([]interface{})
		if !ok || len(words) == 0 {
			return errors.New("keyword-blocklist words must be a nonempty array of nonblank strings")
		}
		for _, item := range words {
			word, ok := item.(string)
			if !ok || strings.TrimSpace(word) == "" {
				return errors.New("keyword-blocklist words must be a nonempty array of nonblank strings")
			}
		}
	} else {
		var wordCount int
		if hasWords {
			words, ok := cfg["words"].([]interface{})
			if !ok {
				return errors.New("keyword-blocklist words must be a nonempty array of nonblank strings")
			}
			for _, item := range words {
				word, ok := item.(string)
				if !ok || strings.TrimSpace(word) == "" {
					return errors.New("keyword-blocklist words must be a nonempty array of nonblank strings")
				}
			}
			wordCount = len(words)
		}
		patterns, ok := cfg["patterns"].([]interface{})
		if !ok {
			return errors.New("keyword-blocklist patterns must be a nonempty array of valid regex strings")
		}
		for _, item := range patterns {
			raw, ok := item.(string)
			if !ok || strings.TrimSpace(raw) == "" {
				return errors.New("keyword-blocklist patterns must be a nonempty array of valid regex strings")
			}
			if _, err := regexp.Compile(raw); err != nil {
				return errors.New("keyword-blocklist patterns contains an invalid regular expression")
			}
		}
		if wordCount == 0 && len(patterns) == 0 {
			return errors.New("keyword-blocklist patterns must be a nonempty array of valid regex strings")
		}
	}
	if value, present := cfg["whole_word"]; present {
		if _, ok := value.(bool); !ok {
			return errors.New("keyword-blocklist whole_word must be a boolean")
		}
	}
	if value, present := cfg["max_matches"]; present {
		valid := false
		switch n := value.(type) {
		case int:
			valid = n > 0
		case float64:
			// The exclusive power-of-two bound avoids rounding MaxInt up on
			// 64-bit platforms and matches the constructor's int conversion.
			valid = n > 0 && n < math.Ldexp(1, strconv.IntSize-1) && math.Trunc(n) == n
		}
		if !valid {
			return errors.New("keyword-blocklist max_matches must be a positive integer within the supported range")
		}
	}
	return nil
}

func (g *BlocklistGuardrail) Name() string            { return "keyword-blocklist" }
func (g *BlocklistGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *BlocklistGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *BlocklistGuardrail) ComputesOnly() bool { return true }

// ChecksMessageTexts marks that Check also reads each message of an answer by itself.
func (g *BlocklistGuardrail) ChecksMessageTexts() {}

// MutatesInput tells the dynamic scheduler to run remediation before parallel
// readers and publish only a completed check's private copy.
func (g *BlocklistGuardrail) MutatesInput() bool { return g.remediation != RemediationBlock }

// Check scans messages for blocklisted words/phrases and custom regexes,
// optionally remediating matched spans on input.
func (g *BlocklistGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if err := ctx.Err(); err != nil {
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: fmt.Sprintf("blocklist check interrupted: %v", err),
			Err:     err,
		}
	}
	if input == nil || len(g.patterns) == 0 {
		return &guardrails.CheckResult{Pass: true}
	}

	rem := g.effectiveRemediation(input)
	// Post-stage checks inspect both sides without changing an already sent request.
	if rem != RemediationBlock && input.Request != nil && input.Response == nil {
		matched, spans := g.remediateRequestMessages(ctx, input.Request.Messages, rem)
		if err := ctx.Err(); err != nil {
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: fmt.Sprintf("blocklist check interrupted: %v", err),
				Err:     err,
			}
		}
		return buildRedactedResult(matched, spans, g.maxMatches)
	}

	text := extractAllText(ctx, input)
	if err := ctx.Err(); err != nil {
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: fmt.Sprintf("blocklist check interrupted: %v", err),
			Err:     err,
		}
	}
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}

	var matched []string
	var spans []MatchSpan
	for _, p := range g.patterns {
		select {
		case <-ctx.Done():
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: fmt.Sprintf("blocklist check interrupted: %v", ctx.Err()),
				Err:     ctx.Err(),
			}
		default:
		}
		indices := p.regex.FindAllStringIndex(text, -1)
		if len(indices) == 0 {
			continue
		}
		matched = append(matched, p.original)
		for _, m := range indices {
			if m[1] <= m[0] {
				continue
			}
			spans = append(spans, MatchSpan{
				Pattern: p.original,
				Start:   m[0],
				End:     m[1],
			})
		}
	}

	result := buildResult(matched, spans, g.maxMatches)
	if input.Response != nil && input.RewriteResponse && rem != RemediationBlock {
		matchedIdx := make([]bool, len(g.patterns))
		for i := range input.Response.Choices {
			choice := &input.Response.Choices[i]
			beforeMessage, _ := json.Marshal(choice.Message)
			updated, _, changed := g.remediateMessageContent(ctx, choice.Message.Content, rem, matchedIdx)
			if changed {
				choice.Message.Content = updated
				choice.Logprobs = nil
			}
			guardrails.RewriteCallArguments(ctx, &choice.Message, func(text string, again bool) string {
				replaced, _ := g.detectAndReplaceText(ctx, text, rem, matchedIdx)
				return replaced
			})
			if refusal := choice.Message.Refusal; refusal != nil && *refusal != "" {
				replaced, _ := g.detectAndReplaceText(ctx, *refusal, rem, matchedIdx)
				choice.Message.Refusal = &replaced
			}
			if audio := choice.Message.Audio; audio != nil && audio.Transcript != "" {
				audio.Transcript, _ = g.detectAndReplaceText(ctx, audio.Transcript, rem, matchedIdx)
			}
			afterMessage, _ := json.Marshal(choice.Message)
			if string(beforeMessage) != string(afterMessage) {
				choice.Logprobs = nil
			}
		}
	}
	return result
}

func buildResult(matched []string, spans []MatchSpan, maxMatches int) *guardrails.CheckResult {
	if len(matched) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	score := math.Min(1.0, float64(len(matched))/float64(maxMatches))
	detailSpans := make([]interface{}, len(spans))
	for i, s := range spans {
		detailSpans[i] = map[string]interface{}{
			"pattern": s.Pattern,
			"start":   s.Start,
			"end":     s.End,
		}
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   score,
		Message: fmt.Sprintf("Blocked keywords found: %s", strings.Join(matched, ", ")),
		Details: map[string]interface{}{
			"matched_words": matched,
			"match_count":   len(matched),
			"spans":         detailSpans,
		},
	}
}

// compilePattern converts a blocklist word (with optional * wildcards) into a regex.
func compilePattern(word string, wholeWord bool) blocklistPattern {
	lower := strings.ToLower(word)

	// Split on wildcards, escape each part, rejoin with .*
	parts := strings.Split(lower, "*")
	for i, p := range parts {
		parts[i] = regexp.QuoteMeta(p)
	}
	pattern := strings.Join(parts, ".*")

	if wholeWord {
		pattern = `\b` + pattern + `\b`
	}

	re, err := regexp.Compile("(?i)" + pattern)
	if err != nil {
		return blocklistPattern{original: word}
	}

	return blocklistPattern{original: word, regex: re}
}

func extractAllText(ctx context.Context, input *guardrails.CheckInput) string {
	var parts []string
	if input.Request != nil {
		// Each message's text and its tool calls' arguments
		// (guardrails.MessageText).
		for i := range input.Request.Messages {
			if t, ok := guardrails.MessageText(ctx, &input.Request.Messages[i]); ok {
				parts = append(parts, t)
			}
		}
	}
	if input.Response != nil {
		for _, c := range input.Response.Choices {
			if t, ok := guardrails.MessageText(ctx, &c.Message); ok {
				parts = append(parts, t)
			}
			if c.Message.Refusal != nil && *c.Message.Refusal != "" {
				parts = append(parts, *c.Message.Refusal)
			}
			if c.Message.Audio != nil && c.Message.Audio.Transcript != "" {
				parts = append(parts, c.Message.Audio.Transcript)
			}
		}
	}
	return strings.Join(parts, " ")
}
