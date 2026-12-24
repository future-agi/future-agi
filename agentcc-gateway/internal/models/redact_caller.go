package models

import "context"

// RedactForCallerWithSecrets is RedactForCaller with extra request-scoped
// provider credentials removed verbatim and JSON-escaped alongside the
// gateway's configured secrets and recognized key-shaped values.
func RedactForCallerWithSecrets(message string, secrets ...string) string {
	message = removeNamed(RedactCredentials(message), namedSecrets(secrets))
	return keyShapes.ReplaceAllString(message, "${1}"+redacted)
}

// CallerRedactor captures a detached snapshot of the request's provider
// credentials (from rc, or from ctx when rc is nil) and returns a redactor
// function safe to invoke from a goroutine that may outlive rc.Release().
func CallerRedactor(ctx context.Context, rc *RequestContext) func(string) string {
	if rc == nil && ctx != nil {
		rc = GetRequestContext(ctx)
	}
	secrets := rc.CallerSecrets()
	if len(secrets) == 0 {
		return RedactForCaller
	}
	return func(message string) string {
		return RedactForCallerWithSecrets(message, secrets...)
	}
}
