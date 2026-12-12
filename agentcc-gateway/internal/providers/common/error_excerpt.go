package common

import "github.com/futureagi/agentcc-gateway/internal/models"

// DefaultErrorExcerptLength is the maximum byte length of a raw upstream error
// body included in a provider APIError message before the trailing ellipsis.
const DefaultErrorExcerptLength = 500

// ErrorExcerpt redacts credentials and caller-supplied secrets from a raw
// upstream error body before truncating it to maxLen bytes so a secret split
// across the truncation boundary never leaves its prefix behind.
func ErrorExcerpt(body []byte, maxLen int, secrets ...string) string {
	msg := models.RedactSecrets(string(body), secrets...)
	if maxLen > 0 && len(msg) > maxLen {
		msg = msg[:maxLen] + "..."
	}
	return msg
}
