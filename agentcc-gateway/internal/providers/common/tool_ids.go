package common

import (
	"crypto/sha256"
	"encoding/hex"
	"regexp"
	"strings"
)

var providerToolID = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// SanitizeToolID returns a deterministic provider-safe ID. The digest preserves
// injectivity for IDs that differ only in characters removed by the provider.
func SanitizeToolID(raw string) string {
	if providerToolID.MatchString(raw) {
		return raw
	}
	sum := sha256.Sum256([]byte(raw))
	suffix := hex.EncodeToString(sum[:])[:8]
	var b strings.Builder
	b.WriteString("toolu_")
	for _, c := range raw {
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-' {
			b.WriteRune(c)
		}
	}
	b.WriteByte('_')
	b.WriteString(suffix)
	stem := b.String()
	if len(stem) > 64 {
		// Keep the digest suffix intact so distinct raw IDs remain distinct.
		suffixLen := len(suffix) + 1
		stem = stem[:64-suffixLen] + "_" + suffix
	}
	return stem
}
