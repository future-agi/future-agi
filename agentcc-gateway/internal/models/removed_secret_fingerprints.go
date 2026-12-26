package models

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"net/http"
	"strings"
)

// secretFingerprintKey is a per-process HMAC-SHA256 key used to fingerprint
// adapter-removed credentials without retaining raw secret bytes on errors or
// request contexts.
var secretFingerprintKey = newSecretFingerprintKey()

func newSecretFingerprintKey() [32]byte {
	var key [32]byte
	if _, err := rand.Read(key[:]); err != nil {
		panic("models: initialize secret fingerprint key: " + err.Error())
	}
	return key
}

func fingerprintSecret(secret string) ([32]byte, bool) {
	secret = strings.TrimSpace(secret)
	if len(secret) < minSecretLen {
		return [32]byte{}, false
	}
	mac := hmac.New(sha256.New, secretFingerprintKey[:])
	mac.Write([]byte(secret))
	var sum [32]byte
	mac.Sum(sum[:0])
	return sum, true
}

func appendUniqueFingerprint(dst [][32]byte, fp [32]byte) [][32]byte {
	for i := range dst {
		if hmac.Equal(dst[i][:], fp[:]) {
			return dst
		}
	}
	return append(dst, fp)
}

func secretPresentInText(text string, secret namedSecret) bool {
	if text == "" {
		return false
	}
	single := []namedSecret{secret}
	if len(collectSecretSpans(nil, text, single)) > 0 {
		return true
	}
	return strings.Contains(text, "%") && len(appendPercentEncodedSecretSpans(nil, text, single)) > 0
}

func matchedSecretFingerprints(text string, secrets ...string) [][32]byte {
	if text == "" || len(secrets) == 0 {
		return nil
	}
	var out [][32]byte
	for _, raw := range secrets {
		trimmed := strings.TrimSpace(raw)
		if len(trimmed) < minSecretLen {
			continue
		}
		if !secretPresentInText(text, newNamedSecret(trimmed)) {
			continue
		}
		if fp, ok := fingerprintSecret(trimmed); ok {
			out = appendUniqueFingerprint(out, fp)
		}
	}
	return out
}

func fingerprintsMatchSecrets(fps [][32]byte, secrets []string) bool {
	if len(fps) == 0 || len(secrets) == 0 {
		return false
	}
	for _, secret := range secrets {
		fp, ok := fingerprintSecret(secret)
		if !ok {
			continue
		}
		for i := range fps {
			if hmac.Equal(fps[i][:], fp[:]) {
				return true
			}
		}
	}
	return false
}

// RecordRemovedSecrets fingerprints each entry in secrets that appears in text
// (in any spelling RemoveNamedSecrets matches) using the per-process HMAC key
// and records the digests on e.
func (e *APIError) RecordRemovedSecrets(text string, secrets ...string) {
	if e == nil {
		return
	}
	for _, fp := range matchedSecretFingerprints(text, secrets...) {
		e.removedSecretFingerprints = appendUniqueFingerprint(e.removedSecretFingerprints, fp)
	}
}

// SetRemovedErrorSecrets records on rc the per-process HMAC fingerprints of any
// entries in secrets that appear in text, replacing any fingerprints recorded
// for an earlier attempt on the same request.
func (rc *RequestContext) SetRemovedErrorSecrets(text string, secrets ...string) {
	if rc == nil {
		return
	}
	fps := matchedSecretFingerprints(text, secrets...)
	rc.mu.Lock()
	clear(rc.removedSecretFingerprints)
	rc.removedSecretFingerprints = append(rc.removedSecretFingerprints[:0], fps...)
	rc.mu.Unlock()
}

type removedErrorSecretsSinkKey struct{}

// WithRemovedErrorSecretsSink returns a child context that forwards
// adapter-recorded removed-secret fingerprints directly to rc without exposing
// RequestContext via GetRequestContext.
func WithRemovedErrorSecretsSink(ctx context.Context, rc *RequestContext) context.Context {
	if ctx == nil || rc == nil {
		return ctx
	}
	return context.WithValue(ctx, removedErrorSecretsSinkKey{}, rc)
}

// SetRemovedErrorSecrets records removed-secret fingerprints on the
// RequestContext attached to ctx (via WithRemovedErrorSecretsSink or
// WithRequestContext), if any.
func SetRemovedErrorSecrets(ctx context.Context, text string, secrets ...string) {
	if ctx == nil {
		return
	}
	if rc, ok := ctx.Value(removedErrorSecretsSinkKey{}).(*RequestContext); ok && rc != nil {
		rc.SetRemovedErrorSecrets(text, secrets...)
		return
	}
	if rc := GetRequestContext(ctx); rc != nil {
		rc.SetRemovedErrorSecrets(text, secrets...)
	}
}

// NoteRetryAfter records on the same RequestContext how long the provider's answer to
// a native call asks to wait, for a call that hands back a status and a body only. ""
// takes back what an earlier attempt was told.
func NoteRetryAfter(ctx context.Context, header http.Header) {
	rc, _ := ctx.Value(removedErrorSecretsSinkKey{}).(*RequestContext)
	if rc == nil {
		rc = GetRequestContext(ctx)
	}
	if rc == nil {
		return
	}
	rc.mu.Lock()
	rc.nativeRetryAfter = strings.TrimSpace(header.Get("Retry-After"))
	rc.mu.Unlock()
}

// NativeRetryAfter is what NoteRetryAfter recorded last.
func (rc *RequestContext) NativeRetryAfter() string {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	return rc.nativeRetryAfter
}

// MatchesRemovedSecrets reports whether any removed-secret fingerprint recorded
// on e matches a credential recorded for this request via AddLogSecrets.
func (rc *RequestContext) MatchesRemovedSecrets(e *APIError) bool {
	if rc == nil || e == nil || len(e.removedSecretFingerprints) == 0 {
		return false
	}
	return fingerprintsMatchSecrets(e.removedSecretFingerprints, rc.secretsForLog())
}

// MatchesRemovedErrorSecrets reports whether any removed-secret fingerprint
// recorded on rc (for a native non-streaming error body) matches a credential
// recorded for this request via AddLogSecrets.
func (rc *RequestContext) MatchesRemovedErrorSecrets() bool {
	if rc == nil {
		return false
	}
	rc.mu.Lock()
	var fps [][32]byte
	if len(rc.removedSecretFingerprints) > 0 {
		fps = append([][32]byte(nil), rc.removedSecretFingerprints...)
	}
	rc.mu.Unlock()
	return fingerprintsMatchSecrets(fps, rc.secretsForLog())
}
