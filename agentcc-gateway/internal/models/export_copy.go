package models

import (
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/startregexp"
)

// ExportMetadata returns a copy of request metadata for a reader outside the
// request: the request log, or a guardrail check that runs after the response
// has gone. A guardrail webhook first narrows the metadata to an allowlist of
// its own and then passes it through here too. Entries that carry a
// credential are left out: a key IsCredentialMetadataKey names, or a value
// isCredentialValue recognises, whatever name it is stored under.
//
// md itself is not changed, because later plugins still read it, and the
// copy never shares it: a request's map goes back to the pool and is reused
// by the next request. Nil or empty input, or input with nothing left once
// credentials are removed, gives nil.
func ExportMetadata(md map[string]string) map[string]string {
	if len(md) == 0 {
		return nil
	}
	out := make(map[string]string, len(md))
	for k, v := range md {
		if IsCredentialMetadataKey(k) || isCredentialValue(v) {
			continue
		}
		out[k] = v
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// IsCredentialMetadataKey reports whether a metadata or header name holds a
// credential. The handlers keep the caller's gateway key under
// "authorization" for the auth plugin, and caller metadata keys are
// free-form, so names are compared lower-cased with "_" read as "-", by shape
// as well as by name. Every header the gateway reads a credential from
// (authorization, x-api-key, x-goog-api-key, x-agentcc-provider-key and the
// rest of sensitiveHeaderKeys in plugins/logging) matches.
//
// Counts and identifiers are not credentials: input_tokens,
// input_token_warning, auth_key_id, cache_key and a bare "key" all stay.
func IsCredentialMetadataKey(key string) bool {
	name := strings.ReplaceAll(strings.ToLower(strings.TrimSpace(key)), "_", "-")
	for _, word := range credentialWords {
		if strings.Contains(name, word) {
			return true
		}
	}
	segments := strings.FieldsFunc(name, isMetadataKeySeparator)
	if len(segments) == 0 {
		return false
	}
	last := segments[len(segments)-1]
	// access_token, x-auth-token, idToken. Not input_tokens, which is a count.
	if strings.HasSuffix(last, "token") {
		return true
	}
	// api_key, x-goog-api-key, privateKey. Not cache_key or a bare "key".
	qualifier, endsInKey := strings.CutSuffix(last, "key")
	if !endsInKey {
		return false
	}
	if qualifier == "" && len(segments) > 1 {
		qualifier = segments[len(segments)-2]
	}
	switch qualifier {
	case "api", "auth", "access", "private", "provider", "session", "signing":
		return true
	}
	return false
}

// credentialWords mark a credential wherever they appear in a name.
var credentialWords = []string{
	"authorization", "secret", "password", "passwd", "passphrase",
	"credential", "cookie", "bearer", "signature", "apikey",
}

func isMetadataKeySeparator(r rune) bool {
	return r == '-' || r == '.' || r == ':' || r == '/' || r == ' '
}

// basicCredential matches an HTTP Basic credential, as bearerToken matches a
// Bearer one and with the same minimum length, so an ordinary value such as
// "Basic plan" is kept.
var basicCredential = startregexp.MustCompile(startregexp.Token, []string{"basic"}, `(?i)basic\s+[A-Za-z0-9+/]{16,}=*`)

// minCredentialValueLen is the length of the shortest value
// isCredentialValue can match, an AWS access key ID. Shorter values, which
// most metadata values are, skip the patterns.
const minCredentialValueLen = 20

// isCredentialValue reports whether a metadata value holds a credential,
// whatever name it is stored under: a token shaped like a common provider key
// (keyShapes), or an HTTP Bearer or Basic credential. keyShapes and
// bearerToken are the patterns RedactSecrets removes from text the gateway
// records, so the request log's metadata and its messages agree on what a
// credential looks like.
func isCredentialValue(value string) bool {
	if len(value) < minCredentialValueLen {
		return false
	}
	return keyShapes.MatchString(value) || bearerToken.MatchString(value) || basicCredential.MatchString(value)
}
