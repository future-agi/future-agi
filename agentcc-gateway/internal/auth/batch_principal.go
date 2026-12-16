package auth

import "context"

type batchKeyContextKey struct{}

type batchKeyContext struct {
	keyID string
	orgID string
}

// WithBatchKeyPrincipal attaches a verified API-key identity to an in-process
// batch item context. No network header can install this value, and raw API
// key material is never retained; each item resolves the live key from
// KeyStore so revocation or expiry takes effect immediately.
func WithBatchKeyPrincipal(ctx context.Context, keyID, orgID string) context.Context {
	if keyID == "" {
		return ctx
	}
	return context.WithValue(ctx, batchKeyContextKey{}, batchKeyContext{keyID: keyID, orgID: orgID})
}

// BatchKeyPrincipal returns the in-process batch API-key identity attached to
// ctx, if any.
func BatchKeyPrincipal(ctx context.Context) (keyID, orgID string, ok bool) {
	b, ok := ctx.Value(batchKeyContextKey{}).(batchKeyContext)
	return b.keyID, b.orgID, ok && b.keyID != ""
}

// WithBatchKeyFrom copies any in-process batch API-key identity from from onto
// ctx without carrying any other context values.
func WithBatchKeyFrom(ctx, from context.Context) context.Context {
	if from == nil {
		return ctx
	}
	if b, ok := from.Value(batchKeyContextKey{}).(batchKeyContext); ok && b.keyID != "" {
		return context.WithValue(ctx, batchKeyContextKey{}, b)
	}
	return ctx
}
