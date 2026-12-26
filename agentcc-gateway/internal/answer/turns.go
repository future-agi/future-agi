package answer

import (
	"bytes"
	"context"
	"encoding/json"
	"sync/atomic"
)

// SmallText is the size up to which the work on an answer never waits for its turn.
const SmallText = 64 << 10

type turnsKey struct{}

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
	t, _ := ctx.Value(turnsKey{}).(*turns)
	if t == nil {
		work()
		return
	}
	for seen := t.size.Load(); int64(size) > seen && !t.size.CompareAndSwap(seen, int64(size)); seen = t.size.Load() {
	}
	size = int(t.size.Load())
	if size <= SmallText {
		work()
		return
	}
	defer t.take(size)()
	work()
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
