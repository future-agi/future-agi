package answer

import (
	"bytes"
	"context"
	"encoding/json"
	"sync/atomic"
	"time"
)

// SmallText is the size up to which the work on an answer never waits for its turn.
const SmallText = 64 << 10

type turnsKey struct{}
type checkTurnsKey struct{}
type providerDoneKey struct{}

type providerDoneStamp struct {
	at atomic.Pointer[time.Time]
}

// NewProviderDoneClock attaches a fresh per-attempt slot to ctx that records
// when the provider finished sending its response bytes (before decode-turn
// waiting and JSON decoding). Always allocates a new slot so retries never
// inherit a prior attempt's timestamp.
func NewProviderDoneClock(ctx context.Context) (context.Context, func() (time.Time, bool)) {
	stamp := &providerDoneStamp{}
	return context.WithValue(ctx, providerDoneKey{}, stamp), func() (time.Time, bool) {
		if ts := stamp.at.Load(); ts != nil {
			return *ts, true
		}
		return time.Time{}, false
	}
}

// WithProviderDoneClock returns ctx's existing per-attempt provider completion
// slot if one is already attached, or creates a fresh one otherwise.
func WithProviderDoneClock(ctx context.Context) (context.Context, func() (time.Time, bool)) {
	stamp, ok := ctx.Value(providerDoneKey{}).(*providerDoneStamp)
	if !ok || stamp == nil {
		return NewProviderDoneClock(ctx)
	}
	return ctx, func() (time.Time, bool) {
		if ts := stamp.at.Load(); ts != nil {
			return *ts, true
		}
		return time.Time{}, false
	}
}

// MarkProviderDone records the timestamp (preserving Go's monotonic clock)
// when the provider's response body has been fully read, before waiting for
// memory, and before waiting for or executing a decode turn. An attempt that
// reads several answers is done with the last one.
func MarkProviderDone(ctx context.Context) {
	now := time.Now()
	setProviderDone(ctx, &now)
}

// setProviderDone records at on the clock of ctx, and for the request of ctx: most
// routes have no clock. It is nil when an answer begins or another call does.
func setProviderDone(ctx context.Context, at *time.Time) {
	if stamp, ok := ctx.Value(providerDoneKey{}).(*providerDoneStamp); ok && stamp != nil {
		stamp.at.Store(at)
	}
	holderOf(ctx).done.at.Store(at)
}

// ProviderDone reports whether the provider finished sending its answer and
// returns the recorded completion timestamp.
func ProviderDone(ctx context.Context) (time.Time, bool) {
	stamp, ok := ctx.Value(providerDoneKey{}).(*providerDoneStamp)
	if !ok || stamp == nil {
		stamp = &holderOf(ctx).done
	}
	if ts := stamp.at.Load(); ts != nil {
		return *ts, true
	}
	return time.Time{}, false
}

// ProviderFinishedInTime reports whether the provider finished delivering its
// response before ctx's deadline expired.
func ProviderFinishedInTime(ctx context.Context) bool {
	doneAt, ok := ProviderDone(ctx)
	if !ok {
		return false
	}
	if deadline, hasDeadline := ctx.Deadline(); hasDeadline {
		return !doneAt.After(deadline)
	}
	return true
}

// turns is how the work on the answers of one request waits for its turn.
type turns struct {
	take func(size int) (leave func())
	size atomic.Int64 // of the largest answer so far
}

// WithTurns returns ctx for a request whose large answers are worked on in turn.
// take waits for a turn for a text of size bytes, and leave ends it. A request that has
// turns keeps them.
func WithTurns(ctx context.Context, take func(size int) (leave func())) context.Context {
	if _, ok := ctx.Value(turnsKey{}).(*turns); ok {
		return ctx
	}
	return context.WithValue(ctx, turnsKey{}, &turns{take: take})
}

// WithTurnsOf returns ctx with the turns of from, for work that outlives the request. Its
// answers share the memory of the request too, unless ctx has its own (WithOwnMemory).
func WithTurnsOf(ctx, from context.Context) context.Context {
	if h, ok := from.Value(holderKey{}).(*holder); ok && ctx.Value(holderKey{}) == nil {
		ctx = context.WithValue(ctx, holderKey{}, h)
	}
	if t, ok := from.Value(turnsKey{}).(*turns); ok {
		return context.WithValue(ctx, turnsKey{}, t)
	}
	return ctx
}

// InTurn runs work, which computes on an answer of size bytes, in the turn of the
// request of ctx. A size that is not known is 0: then the largest answer of the
// request counts. work never waits for a client or a service, nor for another turn.
func InTurn(ctx context.Context, size int, work func()) {
	defer turnOf(ctx, size)()
	work()
}

// WithCheckTurns returns ctx for the checks of an answer that waits for them, however long
// they take: each large step of them has a turn (CheckTurn). A check of any other answer
// starts at once, so that no wait takes from the time of its request.
func WithCheckTurns(ctx context.Context) context.Context {
	return context.WithValue(ctx, checkTurnsKey{}, true)
}

// ChecksTakeTurns says whether ctx is one of WithCheckTurns.
func ChecksTakeTurns(ctx context.Context) bool { return ctx.Value(checkTurnsKey{}) != nil }

// CheckTurn waits for the turn of one step of the checks on the answer of ctx, with size
// as for InTurn. leave ends it, on any goroutine and also when it is called twice. Without
// WithCheckTurns there is no wait.
func CheckTurn(ctx context.Context, size int) (leave func()) {
	if !ChecksTakeTurns(ctx) {
		return func() {}
	}
	return turnOf(ctx, size)
}

// turnOf waits for a turn of the request of ctx, see InTurn.
func turnOf(ctx context.Context, size int) (leave func()) {
	t, _ := ctx.Value(turnsKey{}).(*turns)
	if t == nil {
		return func() {}
	}
	for seen := t.size.Load(); int64(size) > seen && !t.size.CompareAndSwap(seen, int64(size)); seen = t.size.Load() {
	}
	size = int(t.size.Load())
	if size <= SmallText {
		return func() {}
	}
	return t.take(size)
}

// Unmarshal is json.Unmarshal of an answer, in its turn.
func Unmarshal(ctx context.Context, data []byte, v any) (err error) {
	InTurn(ctx, len(data), func() { err = json.Unmarshal(data, v) })
	return err
}

// Encode is the text that a json.Encoder writes for v, an answer for the client, made
// in its turn. Nothing works on the answer after it (Sent).
func Encode(ctx context.Context, v any) (text []byte, err error) {
	var b bytes.Buffer
	InTurn(ctx, 0, func() { err = json.NewEncoder(&b).Encode(v) })
	Sent(ctx)
	return b.Bytes(), err
}
