package logging

import (
	"github.com/futureagi/agentcc-gateway/internal/plugins/otel/redaction"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// redactToolArguments decodes the JSON document carried inside arguments before
// matching patterns. Scanning the serialized string misses escaped characters.
// Invalid or partial stream arguments cannot be interpreted safely, so suppress
// them rather than retain a recoverable fragment. Only this record's copy changes.
// The free text of a custom tool's call is text, whole or not.
func redactToolArguments(arguments string, custom bool, r *privacy.Redactor, mode string) string {
	if custom {
		return redaction.RedactFreeText(arguments, r, mode)
	}
	return redaction.RedactJSON(arguments, r, mode)
}
