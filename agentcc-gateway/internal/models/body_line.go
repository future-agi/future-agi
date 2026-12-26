package models

import "context"

type bodyLineKey struct{}

// WithBodyLine returns ctx for a request whose body keeps others waiting while it
// is decoded. leave lets the next one in; a second call of it does nothing.
func WithBodyLine(ctx context.Context, leave func()) context.Context {
	return context.WithValue(ctx, bodyLineKey{}, leave)
}

// LeaveBodyLine lets the next body be decoded: the one of ctx is decoded, and
// what follows may wait for other services.
func LeaveBodyLine(ctx context.Context) {
	if leave, ok := ctx.Value(bodyLineKey{}).(func()); ok {
		leave()
	}
}
