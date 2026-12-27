package routing

import (
	"context"
	"errors"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ProbeLease owns one admission on the original breaker and recovery generation.
// Completion is exactly once even when terminal and abandonment paths race.
// A nil lease is a valid, disabled-breaker admission.
type ProbeLease struct {
	once       sync.Once
	breaker    *CircuitBreaker
	generation uint64
	secondary  *ProbeLease
}

// JoinProbeLeases links a secondary lease so Complete and Abandon settle both.
func JoinProbeLeases(primary, secondary *ProbeLease) *ProbeLease {
	if primary == nil {
		return secondary
	}
	if secondary == nil {
		return primary
	}
	primary.secondary = secondary
	return primary
}

func (cb *CircuitBreaker) Acquire() (*ProbeLease, bool) {
	if cb == nil {
		return nil, true
	}
	generation, allowed := cb.Allow()
	if !allowed {
		return nil, false
	}
	return &ProbeLease{breaker: cb, generation: generation}, true
}

// Abandon releases capacity without recording recovery or changing failure time.
func (l *ProbeLease) Abandon() {
	if l != nil {
		l.once.Do(func() {
			if l.breaker != nil {
				l.breaker.RecordFailure(l.generation, nil)
			}
			if l.secondary != nil {
				l.secondary.Abandon()
			}
		})
	}
}

// Complete classifies the raw upstream outcome before cleanup cancellation or
// conversion to a client-facing error. The context belongs to the call lifetime.
// A gateway tool refusal and an error from before the adapter sent anything
// (models.NotSent) made no upstream call, so they release the lease
// without recording an outcome, like a dispatch rejection. So does a call its
// caller ended, by leaving or by its own time limit (models.CallEndedByCaller).
func (l *ProbeLease) Complete(ctx context.Context, err error) {
	if l == nil {
		return
	}
	// A skipped hop sent nothing: the error it carries is another provider's.
	if DispatchRejection(err) != nil || IsGatewayToolRefusal(err) || IsHopSkipped(err) || models.NotSent(err) ||
		models.CallEndedByCaller(ctx, err) || (ctx.Err() == nil && errors.Is(err, context.Canceled)) {
		l.Abandon()
		return
	}
	if ctx.Err() != nil && !models.ProviderFailureAnswer(err) {
		if err == nil && errors.Is(ctx.Err(), context.DeadlineExceeded) && answer.ProviderFinishedInTime(ctx) {
			// The provider delivered its last byte before the deadline; any
			// deadline expiry happened while the gateway waited for or ran its
			// own decode turn. Do not penalize the provider's circuit breaker.
		} else {
			err = ctx.Err()
		}
	}
	l.once.Do(func() {
		if l.breaker != nil {
			if err == nil {
				l.breaker.RecordSuccess(l.generation)
			} else {
				l.breaker.RecordFailure(l.generation, err)
			}
		}
		if l.secondary != nil {
			l.secondary.Complete(ctx, err)
		}
	})
}
