package blocklist

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

var _ guardrails.InputRemediator = (*BlocklistGuardrail)(nil)

// Remediation defines how matched blocklist spans are handled on input.
type Remediation int

const (
	// RemediationBlock reports matches without mutating content.
	RemediationBlock Remediation = iota
	// RemediationMask replaces matched spans with ***.
	RemediationMask
	// RemediationRedact replaces matched spans with [REDACTED:blocklist].
	RemediationRedact
	// RemediationHash replaces matched spans with [SHA:<hash8>].
	RemediationHash
)

// MatchSpan records the byte offsets of a blocklist or custom-regex match.
type MatchSpan struct {
	Pattern  string
	Redacted string
	Start    int
	End      int
}

func parseRemediation(s string) Remediation {
	switch strings.ToLower(s) {
	case "mask":
		return RemediationMask
	case "redact":
		return RemediationRedact
	case "hash":
		return RemediationHash
	default:
		return RemediationBlock
	}
}

func remediateValue(value string, rem Remediation) string {
	switch rem {
	case RemediationMask:
		return "***"
	case RemediationRedact:
		return "[REDACTED:blocklist]"
	case RemediationHash:
		h := sha256.Sum256([]byte(value))
		return fmt.Sprintf("[SHA:%x]", h[:4])
	default:
		return "[REDACTED:blocklist]"
	}
}

func compileRegexPattern(raw string) blocklistPattern {
	re, err := regexp.Compile(raw)
	if err != nil {
		return blocklistPattern{original: raw}
	}
	return blocklistPattern{original: raw, regex: re}
}

func (g *BlocklistGuardrail) effectiveRemediation(input *guardrails.CheckInput) Remediation {
	if g.remediation != RemediationBlock {
		return g.remediation
	}
	if input != nil && input.Action == guardrails.ActionRedact {
		return RemediationRedact
	}
	return RemediationBlock
}

func (g *BlocklistGuardrail) remediateRequestMessages(ctx context.Context, messages []models.Message, rem Remediation) ([]string, []MatchSpan) {
	matchedIdx := make([]bool, len(g.patterns))
	var spans []MatchSpan
	for i := range messages {
		select {
		case <-ctx.Done():
			return collectMatchedPatterns(g.patterns, matchedIdx), spans
		default:
		}
		updated, foundSpans, mutated := g.remediateMessageContent(ctx, messages[i].Content, rem, matchedIdx)
		if len(foundSpans) > 0 {
			spans = append(spans, foundSpans...)
		}
		if mutated {
			messages[i].Content = updated
		}
	}
	return collectMatchedPatterns(g.patterns, matchedIdx), spans
}

func (g *BlocklistGuardrail) remediateMessageContent(ctx context.Context, raw json.RawMessage, rem Remediation, matchedIdx []bool) (json.RawMessage, []MatchSpan, bool) {
	if len(raw) == 0 {
		return raw, nil, false
	}

	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		if s == "" {
			return raw, nil, false
		}
		replaced, spans := g.detectAndReplaceText(ctx, s, rem, matchedIdx)
		if len(spans) == 0 || replaced == s {
			return raw, spans, false
		}
		updated, err := json.Marshal(replaced)
		if err != nil {
			return raw, spans, false
		}
		return updated, spans, true
	}

	var parts []map[string]json.RawMessage
	if err := json.Unmarshal(raw, &parts); err == nil {
		var all []MatchSpan
		mutated := false
		for i, part := range parts {
			var kind string
			if json.Unmarshal(part["type"], &kind) != nil || kind != "text" {
				continue
			}
			var partText string
			if json.Unmarshal(part["text"], &partText) != nil || partText == "" {
				continue
			}
			replaced, spans := g.detectAndReplaceText(ctx, partText, rem, matchedIdx)
			if len(spans) > 0 {
				all = append(all, spans...)
			}
			if len(spans) == 0 || replaced == partText {
				continue
			}
			if updatedText, err := json.Marshal(replaced); err == nil {
				parts[i]["text"] = updatedText
				mutated = true
			}
		}
		if !mutated {
			return raw, all, false
		}
		updated, err := json.Marshal(parts)
		if err != nil {
			return raw, all, false
		}
		return updated, all, true
	}

	return raw, nil, false
}

func (g *BlocklistGuardrail) detectAndReplaceText(ctx context.Context, text string, rem Remediation, matchedIdx []bool) (string, []MatchSpan) {
	var spans []MatchSpan
	for idx, p := range g.patterns {
		select {
		case <-ctx.Done():
			return applySpanReplacements(text, spans), spans
		default:
		}
		indices := p.regex.FindAllStringIndex(text, -1)
		if len(indices) == 0 {
			continue
		}
		matchedIdx[idx] = true
		for _, m := range indices {
			if m[1] <= m[0] {
				continue
			}
			spans = append(spans, MatchSpan{
				Pattern:  p.original,
				Redacted: remediateValue(text[m[0]:m[1]], rem),
				Start:    m[0],
				End:      m[1],
			})
		}
	}
	if len(spans) == 0 {
		return text, nil
	}
	return applySpanReplacements(text, spans), spans
}

func collectMatchedPatterns(patterns []blocklistPattern, matchedIdx []bool) []string {
	var matched []string
	for i, ok := range matchedIdx {
		if ok {
			matched = append(matched, patterns[i].original)
		}
	}
	return matched
}

// applySpanReplacements replaces all matched byte spans in text in a single
// left-to-right pass after merging overlapping intervals so overlapping
// keywords or custom regexes never panic or leave partial fragments behind.
func applySpanReplacements(text string, matches []MatchSpan) string {
	type span struct {
		start       int
		end         int
		replacement string
	}
	spans := make([]span, 0, len(matches))
	for _, m := range matches {
		if m.Start < 0 || m.End <= m.Start || m.End > len(text) {
			continue
		}
		spans = append(spans, span{
			start:       m.Start,
			end:         m.End,
			replacement: m.Redacted,
		})
	}
	if len(spans) == 0 {
		return text
	}
	sort.Slice(spans, func(i, j int) bool {
		if spans[i].start != spans[j].start {
			return spans[i].start < spans[j].start
		}
		if spans[i].end != spans[j].end {
			return spans[i].end > spans[j].end
		}
		return spans[i].replacement < spans[j].replacement
	})
	merged := make([]span, 0, len(spans))
	for _, s := range spans {
		if n := len(merged); n > 0 && s.start < merged[n-1].end {
			if s.end > merged[n-1].end {
				merged[n-1].end = s.end
			}
			continue
		}
		merged = append(merged, s)
	}
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for _, s := range merged {
		b.WriteString(text[pos:s.start])
		b.WriteString(s.replacement)
		pos = s.end
	}
	b.WriteString(text[pos:])
	return b.String()
}

func buildRedactedResult(matched []string, spans []MatchSpan, maxMatches int) *guardrails.CheckResult {
	if len(matched) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	score := math.Min(1.0, float64(len(matched))/float64(maxMatches))
	detailSpans := make([]interface{}, len(spans))
	for i, s := range spans {
		detailSpans[i] = map[string]interface{}{
			"start":    s.Start,
			"end":      s.End,
			"redacted": s.Redacted,
		}
	}

	msg := fmt.Sprintf("Redacted blocklist matches (%d found)", len(spans))
	if len(spans) == 0 {
		msg = fmt.Sprintf("Blocklist matches detected (%d found)", len(matched))
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   score,
		Message: msg,
		Details: map[string]interface{}{
			"match_count": len(matched),
			"spans":       detailSpans,
		},
	}
}
