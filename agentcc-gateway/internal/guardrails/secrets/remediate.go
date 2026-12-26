package secrets

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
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
		for _, m := range matches {
			if m[1] <= m[0] {
				continue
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

func (g *SecretsGuardrail) remediateRequestMessages(ctx context.Context, messages []models.Message, rem Remediation) []secretMatch {
	var all []secretMatch
	for i := range messages {
		select {
		case <-ctx.Done():
			return all
		default:
		}
		updated, found, mutated := g.remediateMessageContent(ctx, messages[i].Content, rem)
		if len(found) > 0 {
			all = append(all, found...)
		}
		if mutated {
			messages[i].Content = updated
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

func (g *SecretsGuardrail) remediateMessageContent(ctx context.Context, raw json.RawMessage, rem Remediation) (json.RawMessage, []secretMatch, bool) {
	var all []secretMatch
	updated, mutated := models.RewriteContent(raw, func(text string) string {
		found := g.detectSpans(ctx.Done(), text, rem)
		all = append(all, found...)
		return applySpanReplacements(text, found)
	})
	return updated, all, mutated
}

// applySpanReplacements replaces all matched byte spans in text in a single
// left-to-right pass after merging overlapping intervals so overlapping
// detectors never panic or leave partial secret fragments behind.
func applySpanReplacements(text string, matches []secretMatch) string {
	type span struct {
		start       int
		end         int
		secretType  string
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
			secretType:  m.SecretType,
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
		return spans[i].secretType < spans[j].secretType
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
