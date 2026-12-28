package models

import (
	"context"
	"sync/atomic"
)

type streamAcceptanceKey struct{}

// CostLookup names a generation whose provider tells its cost later. Only the key
// that made the call may ask: Credential is its CredentialFingerprint. The zero value
// is a call whose cost cannot be asked for.
type CostLookup struct {
	GenerationID string
	Credential   string
}

// StreamAcceptance is what a stream adapter learned from the headers of a successful
// upstream response.
type StreamAcceptance struct {
	accepted   atomic.Bool
	costLookup atomic.Pointer[CostLookup]
}

// Load reports whether the upstream accepted the stream.
func (a *StreamAcceptance) Load() bool { return a.accepted.Load() }

// CostLookup is where the stream's cost can be asked for later.
func (a *StreamAcceptance) CostLookup() CostLookup {
	if l := a.costLookup.Load(); l != nil {
		return *l
	}
	return CostLookup{}
}

// ObserveStreamAcceptance tracks a successful upstream HTTP response separately
// from its first model chunk. The adapter only marks it after accepting status
// headers; a failed connection, refusal, or undispatched call never marks it.
func ObserveStreamAcceptance(ctx context.Context) (context.Context, *StreamAcceptance) {
	accepted := &StreamAcceptance{}
	return context.WithValue(ctx, streamAcceptanceKey{}, accepted), accepted
}

// MarkStreamAccepted is called by a stream adapter after successful headers.
func MarkStreamAccepted(ctx context.Context) {
	if accepted, ok := ctx.Value(streamAcceptanceKey{}).(*StreamAcceptance); ok {
		accepted.accepted.Store(true)
	}
}

// MarkStreamCostLookup is called before MarkStreamAccepted by the adapter of a
// provider that tells a generation's cost later.
func MarkStreamCostLookup(ctx context.Context, lookup CostLookup) {
	if accepted, ok := ctx.Value(streamAcceptanceKey{}).(*StreamAcceptance); ok {
		accepted.costLookup.Store(&lookup)
	}
}
