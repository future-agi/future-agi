package routing

import (
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An error from before the adapter sent anything says nothing about the provider. It
// neither opens nor closes the circuit, and gives its probe back. A connection that
// failed is no such error.
func TestAnErrorFromBeforeTheCallLeavesTheCircuit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		notSent := models.ErrGatewayTimeout("timed out while the request was prepared")
		notSent.NotSent = true
		noConnection := models.ErrUpstreamProvider(0, "request failed: connection refused")
		cb := NewCircuitBreaker("p", config.CircuitBreakerConfig{
			Enabled: true, FailureThreshold: 2, SuccessThreshold: 1, Cooldown: time.Minute, HalfOpenMaxProbes: 1,
		}, nil)
		fail := func(err error) {
			t.Helper()
			generation, allowed := cb.Allow()
			if !allowed {
				t.Fatalf("the circuit is %v and takes no call", cb.State())
			}
			cb.RecordFailure(generation, err)
		}
		for range 3 {
			fail(notSent)
		}
		fail(noConnection)
		if cb.State() != StateClosed {
			t.Fatalf("one failure and three errors from before the call: %v, want closed", cb.State())
		}
		fail(noConnection)
		if cb.State() != StateOpen {
			t.Fatalf("two failed connections: %v, want open", cb.State())
		}
		time.Sleep(time.Minute)
		for range 3 { // the only probe is free again each time
			fail(notSent)
			if cb.State() != StateHalfOpen {
				t.Fatalf("after a probe that was not sent: %v, want half-open", cb.State())
			}
		}
		generation, _ := cb.Allow()
		cb.RecordSuccess(generation)
		if cb.State() != StateClosed {
			t.Fatalf("after a good probe: %v, want closed", cb.State())
		}
	})
}
