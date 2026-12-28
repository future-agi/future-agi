package routing

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

func TestProbeLeaseSuccessWhenProviderFinishedBeforeDecodeTurnDeadline(t *testing.T) {
	cfg := probeLeaseConfig(1)
	cfg.SuccessThreshold = 1
	cfg.OnStatusCodes = []int{500}
	cb := NewCircuitBreaker("p", cfg, nil)
	recordAdmittedFailure(t, cb, serverErr())
	expireProbeCooldown(cb)

	l := mustAcquireProbe(t, cb)

	// Give the attempt a short deadline, record provider completion inside
	// answer.Read before the deadline, and simulate a decode-turn wait that
	// outlives the deadline.
	baseCtx, cancel := context.WithTimeout(context.Background(), 40*time.Millisecond)
	defer cancel()
	ctx, _ := answer.WithProviderDoneClock(baseCtx)
	ctx = answer.WithTurns(ctx, func(size int) func() {
		time.Sleep(60 * time.Millisecond)
		return func() {}
	})

	largeBody := `{"text":"` + strings.Repeat("a", 80<<10) + `"}`
	if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(largeBody)), ContentLength: -1}, 1<<20); err != nil {
		t.Fatalf("answer.Read: %v", err)
	}
	if ctx.Err() != context.DeadlineExceeded {
		t.Fatalf("expected deadline to expire during decode turn wait, got %v", ctx.Err())
	}

	l.Complete(ctx, nil)
	if cb.State() != StateClosed {
		t.Fatalf("circuit breaker state = %v, want StateClosed when provider finished before deadline", cb.State())
	}
}
