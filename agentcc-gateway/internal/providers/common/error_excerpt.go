package common

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// DefaultErrorExcerptLength is the maximum byte length of a raw upstream error
// body included in a provider APIError message before the trailing ellipsis.
const DefaultErrorExcerptLength = 500

// ErrorExcerpt removes the caller-supplied secrets (the provider's own keys)
// exactly, then anything that reads as a credential, from a raw upstream error
// body, and only then truncates it to maxLen bytes: a secret that crosses the
// truncation boundary is removed whole, and the pattern pass cannot split a
// key before its exact removal.
func ErrorExcerpt(body []byte, maxLen int, secrets ...string) string {
	msg := privacy.RedactCredentials(models.RemoveNamedSecrets(string(body), secrets...), ProviderRedacted)
	if maxLen > 0 && len(msg) > maxLen {
		msg = msg[:maxLen] + "..."
	}
	return msg
}
