package models

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"sync/atomic"
	"time"
)

// ErrRequestTimeLimit is the cause of a context that the request's own time
// limit ended: the client's timeout header (middleware.Timeout), or its
// x-agentcc-deadline-ms (the server's attempt contexts). context.Cause reads
// it, so the gateway can tell that limit from its own timeouts for a model. It
// is a context.DeadlineExceeded to errors.Is and reads the same, so a caller
// that sees it where it saw the bare deadline error decides as before.
// RequestTimeLimit is the same cause with the limit the request asked for.
var ErrRequestTimeLimit error = requestTimeLimit{}

type requestTimeLimit struct{ limit time.Duration }

// RequestTimeLimit is ErrRequestTimeLimit (errors.Is matches it) for a request
// that asked to be ended after limit.
func RequestTimeLimit(limit time.Duration) error { return requestTimeLimit{limit} }

func (requestTimeLimit) Error() string   { return context.DeadlineExceeded.Error() }
func (requestTimeLimit) Unwrap() error   { return context.DeadlineExceeded }
func (requestTimeLimit) Timeout() bool   { return true }
func (requestTimeLimit) Temporary() bool { return true }
func (requestTimeLimit) Is(target error) bool {
	_, ok := target.(requestTimeLimit)
	return ok
}

type gatewayTimeoutKey struct{}

// WithGatewayTimeout gives ctx a place for the gateway's own timeout for the
// request, which is known only once the model is: SetGatewayTimeout fills it.
func WithGatewayTimeout(ctx context.Context) context.Context {
	return context.WithValue(ctx, gatewayTimeoutKey{}, new(atomic.Int64))
}

// SetGatewayTimeout records the timeout the gateway would have given the
// request had its caller set none. A ctx without WithGatewayTimeout ignores it.
func SetGatewayTimeout(ctx context.Context, d time.Duration) {
	if own, ok := ctx.Value(gatewayTimeoutKey{}).(*atomic.Int64); ok {
		own.Store(int64(d))
	}
}

// GatewayTimeout is the timeout SetGatewayTimeout recorded, 0 when none is known.
func GatewayTimeout(ctx context.Context) time.Duration {
	if own, ok := ctx.Value(gatewayTimeoutKey{}).(*atomic.Int64); ok {
		return time.Duration(own.Load())
	}
	return 0
}

// EndedByCaller reports whether the caller ended ctx: its client went away, or
// its own time limit passed (ErrRequestTimeLimit) before the gateway's own
// timeout for the request would have. Neither says anything about the
// provider, so neither counts toward its circuit, health or latency. The
// gateway's own timeouts do count, and so does a caller's limit that is no
// shorter: a provider silent for that long has failed by the gateway's rule.
func EndedByCaller(ctx context.Context) bool {
	return EndedByCallerWithin(ctx, GatewayTimeout(ctx))
}

// EndedByCallerWithin is EndedByCaller for a call the gateway gives a timeout
// of its own, gateway; 0 when it is not known, and then any caller limit is
// the caller's.
func EndedByCallerWithin(ctx context.Context, gateway time.Duration) bool {
	// Contexts with one deadline each have a timer of their own: an attempt's
	// can end a moment before ctx's does. Wait for ctx to say why it ended.
	if deadline, ok := ctx.Deadline(); ok && !time.Now().Before(deadline) {
		<-ctx.Done()
	}
	cause := EndCause(ctx)
	if errors.Is(ctx.Err(), context.Canceled) {
		return true
	}
	var own requestTimeLimit
	return errors.As(cause, &own) && (gateway <= 0 || own.limit < gateway)
}

// CallEndedByCaller is EndedByCaller for a call that returned err, and says the
// same of a stream that a limit on the whole call cut while it still arrived
// (StreamCutWhileArriving). A 429 or 5xx the provider answered before the
// caller's time ran out, in the wait before a retry, is still the provider's.
func CallEndedByCaller(ctx context.Context, err error) bool {
	if !EndedByCaller(ctx) && !StreamCutWhileArriving(ctx) {
		return false
	}
	return errors.Is(ctx.Err(), context.Canceled) || !ProviderFailureAnswer(err)
}

// ProviderFailureAnswer reports whether err is a 429 or 5xx the provider
// itself answered. A bare 502 does not count: the adapters also give that
// status to a provider that closed the call without an answer.
func ProviderFailureAnswer(err error) bool {
	var apiErr *APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	status := apiErr.ProviderStatus
	if status == 0 && apiErr.UpstreamStatus != http.StatusBadGateway {
		status = apiErr.UpstreamStatus
	}
	return status == http.StatusTooManyRequests || status >= http.StatusInternalServerError
}

// ErrServerShutdown is the cause of a request context that the gateway's own
// shutdown deadline ended.
var ErrServerShutdown = errors.New("server shutdown")

// ErrBatchCut is ErrServerShutdown for an item of a batch: its call still ran when the
// gateway had to end, or this gateway lost the batch. Nobody gets the answer, so the
// organization does not pay for the call on Future AGI credits.
var ErrBatchCut = fmt.Errorf("%w: the batch ends", ErrServerShutdown)

type serverStopKey struct{}

// WithServerStop is ctx with the context that ends when the gateway cancels
// its requests, for work that goes on after its request's own context has
// ended: that one cannot tell it of a stop.
func WithServerStop(ctx, stop context.Context) context.Context {
	return context.WithValue(ctx, serverStopKey{}, stop)
}

// ServerStop is the context that WithServerStop put into ctx, or nil.
func ServerStop(ctx context.Context) context.Context {
	stop, _ := ctx.Value(serverStopKey{}).(context.Context)
	return stop
}

// ShutdownError is the error of a provider call that returned err when the
// gateway's shutdown cut it: the gateway's own 503, neither the client's
// cancel nor the provider's failure. nil when the shutdown did not end ctx, or
// when the provider had already answered with a failure of its own (a wait
// before a retry).
func ShutdownError(ctx context.Context, err error) *APIError {
	if !errors.Is(EndCause(ctx), ErrServerShutdown) || ProviderFailureAnswer(err) {
		return nil
	}
	return &APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    ErrTypeServer,
		Code:    "server_shutdown",
		Message: "gateway is shutting down before the request finished",
	}
}

// ErrEndedBeforeCall is the error of a request whose context ended before its
// provider call: the gateway's shutdown (ShutdownError), else a timeout.
func ErrEndedBeforeCall(ctx context.Context) *APIError {
	if cut := ShutdownError(ctx, ctx.Err()); cut != nil {
		return cut
	}
	return ErrRequestTimeout("request timed out before provider call")
}

// ErrEndedBeforeSend is ErrEndedBeforeCall for a call whose adapter had sent nothing
// (APIError.NotSent).
func ErrEndedBeforeSend(ctx context.Context) *APIError {
	err := ErrEndedBeforeCall(ctx)
	err.NotSent = true
	return err
}
