package guardrails

import "encoding/json"

// ExtractContentText reads a JSON string or joins nonempty text parts with spaces.
// It shares the canonical ContentText contract used across all gateway checks.
func ExtractContentText(raw json.RawMessage) (string, bool) {
	return ContentText(raw)
}
