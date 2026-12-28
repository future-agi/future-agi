package models

import "context"

// LogRow is a request's row for the request log, built and not sent yet.
type LogRow interface {
	Send()
	// DropBodies frees the request and response bodies that the row holds.
	DropBodies()
}

type logRowTakerKey struct{}

// WithLogRowTaker returns a context whose request gives its log row to take when
// it ends in an error before it was sent to a model. take then sends the row or
// drops it. Every other row is sent as usual.
func WithLogRowTaker(ctx context.Context, take func(LogRow)) context.Context {
	return context.WithValue(ctx, logRowTakerKey{}, take)
}

// LogRowTaker is the taker that ctx carries, nil when none.
func LogRowTaker(ctx context.Context) func(LogRow) {
	take, _ := ctx.Value(logRowTakerKey{}).(func(LogRow))
	return take
}
