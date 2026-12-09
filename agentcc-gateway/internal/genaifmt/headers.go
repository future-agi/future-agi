package genaifmt

import "net/http"

// forwardedHeaders are the caller headers the native GenAI path passes on to
// Google. A caller authenticates to this gateway, not to Google, so its key
// (x-goog-api-key) stays here, and so does every other x-goog-* header, any of
// which could pick the upstream credential, identity or quota project. Google
// gets the provider's configured credential and nothing in its place.
var forwardedHeaders = map[string]bool{
	"X-Goog-Api-Client": true,
}

// IsForwardedHeader reports whether a caller header may be passed upstream on
// the native GenAI path. Names match in any letter case.
func IsForwardedHeader(name string) bool {
	return forwardedHeaders[http.CanonicalHeaderKey(name)]
}

// ForwardedHeaders returns the caller headers in h that the native GenAI path
// passes upstream, keyed by canonical name, first value only.
func ForwardedHeaders(h http.Header) map[string]string {
	out := make(map[string]string)
	for name, values := range h {
		if len(values) > 0 && IsForwardedHeader(name) {
			out[http.CanonicalHeaderKey(name)] = values[0]
		}
	}
	return out
}
