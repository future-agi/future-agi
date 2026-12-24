package models

import "context"

type wholeRequestKey struct{}

// WithWholeRequest returns ctx for a route whose request goes on after ctx has
// ended, as a voice session does after the time to connect: whole is the context
// that ends with the request.
func WithWholeRequest(ctx, whole context.Context) context.Context {
	return context.WithValue(ctx, wholeRequestKey{}, whole)
}

// WholeRequest is the context that ends with the request: ctx itself, unless a
// route gave another one.
func WholeRequest(ctx context.Context) context.Context {
	if whole, ok := ctx.Value(wholeRequestKey{}).(context.Context); ok {
		return whole
	}
	return ctx
}
