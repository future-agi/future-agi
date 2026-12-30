package secrets

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"regexp"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

var _ guardrails.InputRemediator = (*SecretsGuardrail)(nil)

// Remediation defines how detected secrets are handled on input.
type Remediation int

const (
	// RemediationBlock reports secrets without mutating content.
	RemediationBlock Remediation = iota
	// RemediationMask replaces secrets with ***.
	RemediationMask
	// RemediationRedact replaces secrets with [REDACTED:<type>].
	RemediationRedact
	// RemediationHash replaces secrets with [SHA:<hash8>].
	RemediationHash
)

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

func remediateValue(value, secretType string, rem Remediation) string {
	switch rem {
	case RemediationMask:
		return "***"
	case RemediationRedact:
		return fmt.Sprintf("[REDACTED:%s]", secretType)
	case RemediationHash:
		h := sha256.Sum256([]byte(value))
		return fmt.Sprintf("[SHA:%x]", h[:4])
	default:
		return redact(value)
	}
}

func (g *SecretsGuardrail) effectiveRemediation(input *guardrails.CheckInput) Remediation {
	if g.remediation != RemediationBlock {
		return g.remediation
	}
	if input != nil && input.Action == guardrails.ActionRedact {
		return RemediationRedact
	}
	return RemediationBlock
}

// detectSpans finds the secrets in text. After stop it starts no more patterns.
func (g *SecretsGuardrail) detectSpans(stop <-chan struct{}, text string, rem Remediation) []secretMatch {
	var detections []secretMatch
	for _, d := range g.detectors {
		if !d.canMatch(text) {
			continue
		}
		if stopped(stop) {
			return detections
		}
		matches := d.pattern.FindAllStringIndex(text, -1)
		keyEnd := 0 // where the private key rewritten last ends
		for _, m := range matches {
			if m[1] <= m[0] {
				continue
			}
			if rem != RemediationBlock && d.secretType == privateKeyType {
				if m[0] < keyEnd {
					continue // in that key, which is rewritten whole
				}
				m[1] = privateKeyEnd(text, m[1])
				keyEnd = m[1]
			}
			val := text[m[0]:m[1]]
			displayed := redact(val)
			if rem != RemediationBlock {
				displayed = remediateValue(val, d.secretType, rem)
			}
			detections = append(detections, secretMatch{
				SecretType: d.secretType,
				Redacted:   displayed,
				Start:      m[0],
				End:        m[1],
			})
		}
	}
	return detections
}

// detectKinds is the kinds of secret that detectSpans finds in text. It looks for
// one match of each pattern, since no pattern matches an empty text.
func (g *SecretsGuardrail) detectKinds(stop <-chan struct{}, text string) (kinds []string) {
	for _, d := range g.detectors {
		if !d.canMatch(text) {
			continue
		}
		if stopped(stop) {
			return kinds
		}
		if d.pattern.MatchString(text) {
			kinds = append(kinds, d.secretType)
		}
	}
	return kinds
}

func stopped(stop <-chan struct{}) bool {
	select {
	case <-stop:
		return true
	default:
		return false
	}
}

// privateKeyType's pattern matches the line a private key starts with, which
// is enough to report one. To rewrite one takes the whole key.
const privateKeyType = "private_key"

var privateKeyLastLine = regexp.MustCompile(`-----END\s+(?:(?:RSA|EC|DSA|OPENSSH|PGP|ENCRYPTED)\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----`)

// privateKeyEnd is where the private key whose first line ends at from in
// text ends: after its last line, or where text does when the last line is
// missing.
func privateKeyEnd(text string, from int) int {
	if last := privateKeyLastLine.FindStringIndex(text[from:]); last != nil {
		return from + last[1]
	}
	return len(text)
}

// remediateRequestMessages rewrites the secrets in each message's content
// (rewriteContent) and in the arguments of the calls it makes
// (guardrails.RewriteCallArguments), and returns them. Each match's offsets
// are in the text it was found in.
func (g *SecretsGuardrail) remediateRequestMessages(ctx context.Context, messages []models.Message, rem Remediation) []secretMatch {
	var all []secretMatch
	for i := range messages {
		if ctx.Err() != nil {
			return all
		}
		if i > 0 {
			all = append(all, g.remediateAnswer(ctx, messages[i-1], &messages[i], rem)...)
		}
		content, changed := rewriteContent(messages[i].Content, func(text string) []secretMatch {
			found := g.detectSpans(ctx.Done(), text, rem)
			all = append(all, found...)
			return found
		})
		if changed {
			messages[i].Content = content
		}
		guardrails.RewriteCallArguments(ctx, &messages[i], func(text string, again bool) string {
			found := g.detectSpans(ctx.Done(), text, rem)
			if !again {
				all = append(all, found...)
			}
			return applySpanReplacements(text, found)
		})
	}
	return all
}

// remediateMessageContent rewrites the secrets in raw using rewriteContent and
// returns the rewritten content, all matches, and whether content changed.
func (g *SecretsGuardrail) remediateMessageContent(ctx context.Context, raw json.RawMessage, rem Remediation) (json.RawMessage, []secretMatch, bool) {
	var all []secretMatch
	updated, changed := rewriteContent(raw, func(text string) []secretMatch {
		found := g.detectSpans(ctx.Done(), text, rem)
		all = append(all, found...)
		return found
	})
	return updated, all, changed
}

// rewriteContent is raw, a message's content, with what find matches in its
// text (models.ContentText: the string, or the texts of its parts joined with
// a space) replaced where it is. A match that runs over several texts is
// replaced in the first and taken out of the others. Every other byte stays.
func rewriteContent(raw json.RawMessage, find func(text string) []secretMatch) (content json.RawMessage, changed bool) {
	text, ok := models.ContentText(raw)
	if !ok || text == "" {
		return raw, false
	}
	found := mergeSpans(text, find(text))
	if len(found) == 0 {
		return raw, false
	}
	next := 0 // where the next part's text starts in text
	return models.RewriteContent(raw, func(part string) string {
		start, end := next, next+len(part)
		next = end + len(" ")
		// The matches are in order: one that ends before this part reaches no
		// later one.
		for len(found) > 0 && found[0].End <= start {
			found = found[1:]
		}
		var own []secretMatch
		for _, m := range found {
			if m.Start >= end {
				break
			}
			replacement := ""
			if m.Start >= start-len(" ") {
				replacement = m.Redacted
			}
			own = append(own, secretMatch{SecretType: m.SecretType, Redacted: replacement, Start: max(m.Start, start) - start, End: min(m.End, end) - start})
		}
		return applySpanReplacements(part, own)
	})
}

// remediateAnswer rewrites the value at the start of m's text that the end of
// the message before it asks for ("password:"), and returns it: the check
// reads the texts of a request one after the other.
func (g *SecretsGuardrail) remediateAnswer(ctx context.Context, before models.Message, m *models.Message, rem Remediation) []secretMatch {
	asked, _ := guardrails.ContentText(before.Content)
	asked = strings.TrimSpace(asked)
	if !strings.HasSuffix(asked, ":") && !strings.HasSuffix(asked, "=") {
		return nil
	}
	if len(asked) > maxKeywordBytes {
		asked = asked[len(asked)-maxKeywordBytes:]
	}
	var found []secretMatch
	content, changed := rewriteContent(m.Content, func(text string) []secretMatch {
		var answers []secretMatch
		start := len(asked) + len(" ")
		for _, s := range g.detectSpans(ctx.Done(), asked+" "+text, rem) {
			if s.Start < len(asked) && s.End > start {
				found = append(found, s)
				answers = append(answers, secretMatch{SecretType: s.SecretType, Redacted: s.Redacted, Start: 0, End: s.End - start})
			}
		}
		return answers
	})
	if changed {
		m.Content = content
	}
	return found
}

// maxKeywordBytes is how much of the end of a text remediateAnswer reads for
// the keyword of a value: more than any keyword of the patterns.
const maxKeywordBytes = 64

// escapedMatches is the secrets that the messages' texts still hold once
// remediateRequestMessages has rewritten them: in the strings of a text that
// is JSON, written with escapes, so that the text itself does not match. The
// check reads them and does not rewrite them.
func (g *SecretsGuardrail) escapedMatches(ctx context.Context, messages []models.Message, rem Remediation) []secretMatch {
	var found []secretMatch
	for i := range messages {
		models.EachText(messages[i].Content, func(text string) {
			trimmed := strings.TrimSpace(text)
			if trimmed == "" || !strings.ContainsRune(`{["`, rune(trimmed[0])) || !strings.Contains(trimmed, `\`) || ctx.Err() != nil {
				return
			}
			var parts []string
			appendJSONTokenStrings(&parts, trimmed)
			for _, part := range parts {
				found = append(found, g.detectSpans(ctx.Done(), part, rem)...)
			}
		})
	}
	return found
}

// mergeSpans is matches, found in text, in order and without overlaps: the ones
// that overlap become one, replaced as the match that starts first is (the
// longest, of those that start together), so overlapping detectors never leave
// partial secret fragments behind. Matches that are not in text are dropped.
func mergeSpans(text string, matches []secretMatch) []secretMatch {
	spans := make([]secretMatch, 0, len(matches))
	for _, m := range matches {
		if m.Start < 0 || m.End <= m.Start || m.End > len(text) {
			continue
		}
		spans = append(spans, m)
	}
	sort.Slice(spans, func(i, j int) bool {
		if spans[i].Start != spans[j].Start {
			return spans[i].Start < spans[j].Start
		}
		if spans[i].End != spans[j].End {
			return spans[i].End > spans[j].End
		}
		return spans[i].SecretType < spans[j].SecretType
	})
	merged := spans[:0]
	for _, s := range spans {
		if n := len(merged); n > 0 && s.Start < merged[n-1].End {
			merged[n-1].End = max(merged[n-1].End, s.End)
			continue
		}
		merged = append(merged, s)
	}
	return merged
}

// applySpanReplacements replaces all matched byte spans in text in a single
// left-to-right pass after merging overlapping intervals (mergeSpans).
func applySpanReplacements(text string, matches []secretMatch) string {
	merged := mergeSpans(text, matches)
	if len(merged) == 0 {
		return text
	}
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for _, s := range merged {
		b.WriteString(text[pos:s.Start])
		b.WriteString(s.Redacted)
		pos = s.End
	}
	b.WriteString(text[pos:])
	return b.String()
}
