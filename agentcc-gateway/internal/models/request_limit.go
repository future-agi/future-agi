package models

import (
	"context"
	"errors"
	"time"
)

// ErrRequestTimeLimit is the cause of a context that the request's own time
// limit ended: the client's timeout header (middleware.Timeout), or its
// x-agentcc-deadline-ms (the server's attempt contexts). context.Cause reads
// it, so the gateway can tell that limit from its own timeouts for a model. It
// is a context.DeadlineExceeded to errors.Is and reads the same, so a caller
// that sees it where it saw the bare deadline error decides as before.
var ErrRequestTimeLimit error = requestTimeLimit{}

type requestTimeLimit struct{}

func (requestTimeLimit) Error() string   { return context.DeadlineExceeded.Error() }
func (requestTimeLimit) Unwrap() error   { return context.DeadlineExceeded }
func (requestTimeLimit) Timeout() bool   { return true }
func (requestTimeLimit) Temporary() bool { return true }

// EndedByCaller reports whether the caller ended ctx: its client went away, or
// its own time limit passed (ErrRequestTimeLimit). Neither says anything about
// the provider, so neither counts toward its circuit, health or latency. The
// gateway's own timeouts for a call carry no such cause and do count.
func EndedByCaller(ctx context.Context) bool {
	// Contexts with one deadline each have a timer of their own: an attempt's
	// can end a moment before ctx's does. Wait for ctx to say why it ended.
	if deadline, ok := ctx.Deadline(); ok && !time.Now().Before(deadline) {
		<-ctx.Done()
	}
	return errors.Is(ctx.Err(), context.Canceled) || errors.Is(context.Cause(ctx), ErrRequestTimeLimit)
}
