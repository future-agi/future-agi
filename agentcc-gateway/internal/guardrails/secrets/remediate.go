package secrets

import (
	"context"
	"crypto/sha256"
	"fmt"
	"regexp"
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

func (g *SecretsGuardrail) detectSpans(ctx context.Context, text string, rem Remediation) []secretMatch {
	var detections []secretMatch
	for _, d := range g.detectors {
		select {
		case <-ctx.Done():
			return detections
		default:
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
// and in the arguments of the tool calls it makes (guardrails.RewriteMessage),
// and returns them. Each match's offsets are in the text it was found in.
func (g *SecretsGuardrail) remediateRequestMessages(ctx context.Context, messages []models.Message, rem Remediation) []secretMatch {
	var all []secretMatch
	find := func(text string) []guardrails.TextEdit {
		found := g.detectSpans(ctx, text, rem)
		all = append(all, found...)
		edits := make([]guardrails.TextEdit, len(found))
		for i, m := range found {
			edits[i] = guardrails.TextEdit{Start: m.Start, End: m.End, Token: m.Redacted}
		}
		return edits
	}
	for i := range messages {
		if ctx.Err() != nil {
			return all
		}
		if i > 0 {
			all = append(all, g.remediateAnswer(ctx, messages[i-1], &messages[i], rem)...)
		}
		guardrails.RewriteMessage(ctx, &messages[i], find)
	}
	return all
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
	content, changed := guardrails.RewriteContent(m.Content, func(text string) []guardrails.TextEdit {
		var edits []guardrails.TextEdit
		start := len(asked) + len(" ")
		for _, s := range g.detectSpans(ctx, asked+" "+text, rem) {
			if s.Start < len(asked) && s.End > start {
				found = append(found, s)
				edits = append(edits, guardrails.TextEdit{Start: 0, End: s.End - start, Token: s.Redacted})
			}
		}
		return edits
	})
	if changed {
		m.Content = content
	}
	return found
}

// maxKeywordBytes is how much of the end of a text remediateAnswer reads for
// the keyword of a value: more than any keyword of the patterns.
const maxKeywordBytes = 64

// unwrittenMatches is the secrets in what the check reads of the request but
// does not rewrite, once remediateRequestMessages has rewritten the rest:
// names, image URLs, strings a message's text holds as escaped JSON, and the
// request's fields other than its messages (appendRequestFields).
func (g *SecretsGuardrail) unwrittenMatches(ctx context.Context, input *guardrails.CheckInput, rem Remediation) []secretMatch {
	var parts []string
	for _, m := range input.Request.Messages {
		appendContentText(&parts, m.Content)
		parts = append(parts, m.Name)
		for _, call := range m.ToolCalls {
			parts = append(parts, call.Function.Name)
		}
	}
	appendRequestFields(&parts, input.Request)
	if input.InspectionRequest != nil && input.InspectionRequest != input.Request {
		appendRequestFields(&parts, input.InspectionRequest)
	}
	var found []secretMatch
	for _, part := range parts {
		found = append(found, g.detectSpans(ctx, part, rem)...)
	}
	return found
}
