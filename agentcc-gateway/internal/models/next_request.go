package models

import "context"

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
