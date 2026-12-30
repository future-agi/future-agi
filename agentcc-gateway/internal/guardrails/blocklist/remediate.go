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

// remediateRequestMessages rewrites the matches in each message's content
// and in the arguments of the tool calls it makes, and returns the patterns
// that matched and the matches. Each match's offsets are in the text it was
// found in.
func (g *BlocklistGuardrail) remediateRequestMessages(ctx context.Context, messages []models.Message, rem Remediation) ([]string, []MatchSpan) {
	matchedIdx := make([]bool, len(g.patterns))
	var spans []MatchSpan
	for i := range messages {
		if ctx.Err() != nil {
			break
		}
		content, found, _ := g.remediateMessageContent(ctx, messages[i].Content, rem, matchedIdx)
		messages[i].Content = content
		spans = append(spans, found...)
		guardrails.RewriteCallArguments(ctx, &messages[i], func(text string, again bool) string {
			found := g.detectSpans(ctx, text, rem, matchedIdx)
			if !again {
				spans = append(spans, found...)
			}
			return applySpans(text, 0, mergeSpans(found))
		})
	}
	return collectMatchedPatterns(g.patterns, matchedIdx), spans
}

// remediateMessageContent rewrites the matches in the texts of a message's
// content, each in the part it is in: every other byte stays. It finds them in
// the texts joined with a space, as the check reads them (guardrails.ContentText),
// so a match can run over several parts: the first gets its replacement, and it
// is taken out of the others. A pattern may also match a part alone.
func (g *BlocklistGuardrail) remediateMessageContent(ctx context.Context, raw json.RawMessage, rem Remediation, matchedIdx []bool) (json.RawMessage, []MatchSpan, bool) {
	var texts []string
	models.EachText(raw, func(text string) { texts = append(texts, text) })
	if len(texts) == 0 {
		return raw, nil, false
	}
	found := g.detectSpans(ctx, strings.Join(texts, " "), rem, matchedIdx)
	if len(texts) > 1 {
		known := make(map[MatchSpan]bool, len(found))
		for _, m := range found {
			known[m] = true
		}
		start := 0
		for _, text := range texts {
			for _, m := range g.detectSpans(ctx, text, rem, matchedIdx) {
				m.Start, m.End = m.Start+start, m.End+start
				if !known[m] {
					known[m] = true
					found = append(found, m)
				}
			}
			start += len(text) + 1
		}
	}
	spans, start := mergeSpans(found), 0
	content, changed := models.RewriteContent(raw, func(text string) string {
		for len(spans) > 0 && spans[0].End <= start {
			spans = spans[1:]
		}
		rewritten := applySpans(text, start, spans)
		start += len(text) + 1
		return rewritten
	})
	return content, found, changed
}

// detectAndReplaceText detects matches in text and returns the rewritten text
// alongside all matched spans.
func (g *BlocklistGuardrail) detectAndReplaceText(ctx context.Context, text string, rem Remediation, matchedIdx []bool) (string, []MatchSpan) {
	found := g.detectSpans(ctx, text, rem, matchedIdx)
	return applySpans(text, 0, mergeSpans(found)), found
}

// mergeSpans is matches in order and without overlaps: the ones that overlap
// become one, with the replacement of the match that starts first (the longest,
// of those that start together), so no fragment of a match is left behind.
func mergeSpans(matches []MatchSpan) []MatchSpan {
	if len(matches) == 0 {
		return nil
	}
	spans := append([]MatchSpan(nil), matches...)
	sort.Slice(spans, func(i, j int) bool {
		if spans[i].Start != spans[j].Start {
			return spans[i].Start < spans[j].Start
		}
		if spans[i].End != spans[j].End {
			return spans[i].End > spans[j].End
		}
		return spans[i].Redacted < spans[j].Redacted
	})
	merged := spans[:1]
	for _, s := range spans[1:] {
		if last := &merged[len(merged)-1]; s.Start < last.End {
			last.End = max(last.End, s.End)
			continue
		}
		merged = append(merged, s)
	}
	return merged
}

// applySpans is text, which starts at start in the text that the spans are in,
// with each span replaced. The spans are in order and do not overlap
// (mergeSpans). One that starts before text, and before the space between text
// and the one before it, has its replacement there and is only taken out here.
func applySpans(text string, start int, spans []MatchSpan) string {
	var b strings.Builder
	pos, end := 0, start+len(text)
	for _, s := range spans {
		if s.Start >= end {
			break
		}
		if s.End <= start {
			continue
		}
		b.WriteString(text[pos : max(s.Start, start)-start])
		if s.Start >= start-1 {
			b.WriteString(s.Redacted)
		}
		pos = min(s.End, end) - start
	}
	if b.Len() == 0 && pos == 0 {
		return text
	}
	b.WriteString(text[pos:])
	return b.String()
}

// detectSpans finds the matches in text and marks the patterns that matched.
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
