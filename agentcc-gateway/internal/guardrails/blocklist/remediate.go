package blocklist

import (
	"context"
	"crypto/sha256"
	"fmt"
	"math"
	"regexp"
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

// remediateRequestMessages rewrites the matches in each message's content
// and in the arguments of the tool calls it makes (guardrails.RewriteMessage),
// and returns the patterns that matched and the matches. Each match's
// offsets are in the text it was found in.
func (g *BlocklistGuardrail) remediateRequestMessages(ctx context.Context, messages []models.Message, rem Remediation) ([]string, []MatchSpan) {
	matchedIdx := make([]bool, len(g.patterns))
	var spans []MatchSpan
	find := func(text string) []guardrails.TextEdit {
		found := g.detectSpans(ctx, text, rem, matchedIdx)
		spans = append(spans, found...)
		edits := make([]guardrails.TextEdit, len(found))
		for i, m := range found {
			edits[i] = guardrails.TextEdit{Start: m.Start, End: m.End, Token: m.Redacted}
		}
		return edits
	}
	for i := range messages {
		if ctx.Err() != nil {
			break
		}
		guardrails.RewriteMessage(ctx, &messages[i], find)
	}
	return collectMatchedPatterns(g.patterns, matchedIdx), spans
}

func (g *BlocklistGuardrail) detectSpans(ctx context.Context, text string, rem Remediation, matchedIdx []bool) []MatchSpan {
	var spans []MatchSpan
	for idx, p := range g.patterns {
		select {
		case <-ctx.Done():
			return spans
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
	return spans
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
