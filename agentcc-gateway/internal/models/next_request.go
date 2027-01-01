package models

import (
	"context"
	"sync/atomic"
)

type nextRequestKey struct{}

// WithNextRequest returns ctx for an attempt whose server watches what is sent. next
// makes the context of another request of the same attempt.
func WithNextRequest(ctx context.Context, next func(context.Context) context.Context) context.Context {
	return context.WithValue(ctx, nextRequestKey{}, next)
}

// NextRequest is called by an adapter that sends another request in the same attempt,
// after an answer that says that the one before ran nothing. It returns the context to
// send it with. From then on only this request says whether the attempt was sent and
// answered, and so what it is charged for.
func NextRequest(ctx context.Context) context.Context {
	if next, ok := ctx.Value(nextRequestKey{}).(func(context.Context) context.Context); ok {
		return next(ctx)
	}
	return ctx
}

type preparingKey struct{}

// WithPreparing returns ctx for an attempt whose server watches, with on, whether its
// adapter still prepares the request (Preparing).
func WithPreparing(ctx context.Context, on *atomic.Bool) context.Context {
	return context.WithValue(ctx, preparingKey{}, on)
}

// Preparing is called by an adapter before work on its request that can take long, such
// as the download of a file. An attempt that ends before ready is called ended without
// the provider, also when the server sees that end before the adapter's error.
func Preparing(ctx context.Context) (ready func()) {
	on, ok := ctx.Value(preparingKey{}).(*atomic.Bool)
	if !ok {
		return func() {}
	}
	on.Store(true)
	return func() { on.Store(false) }
}
