package routing

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// What counts for a circuit after the time of the call has ended.
func TestTheCircuitAfterTheTimeOfACall(t *testing.T) {
	waited := models.ErrGatewayTimeout("reading the answer timed out")
	waited.WaitedForMemory = true
	refused := models.ErrUpstreamProvider(503, "overloaded")
	refused.WaitedForMemory = true
	for _, tc := range []struct {
		name string
		read bool // an answer of the request was read in full
		errs []error
		want CircuitState // of a circuit that was half-open
	}{
		{"the answer is here", true, []error{nil}, StateClosed},
		{"a stream without an error", false, []error{nil}, StateOpen},
		{"the gateway let the answer wait", false, []error{waited}, StateHalfOpen},
		{"the provider's own refusal, after a wait", false, []error{refused}, StateOpen},
		{"the provider was too slow", false, []error{models.ErrGatewayTimeout("timed out")}, StateOpen},
		{"a wait, then another call that is too slow", false, []error{waited, models.ErrGatewayTimeout("timed out")}, StateOpen},
		{"an answer, then another call that is too slow", true, []error{waited, models.ErrGatewayTimeout("timed out")}, StateOpen},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				cb := NewCircuitBreaker("p", config.CircuitBreakerConfig{
					Enabled: true, FailureThreshold: 1, SuccessThreshold: 1, Cooldown: time.Minute, HalfOpenMaxProbes: 1,
				}, nil)
				recordAdmittedFailure(t, cb, serverErr())
				time.Sleep(time.Minute)
				ctx, done := answer.WithMemory(t.Context(), nil, "", answer.Weight{})
				defer done()
				if tc.read {
					if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader("{}")), ContentLength: -1}, 9); err != nil {
						t.Fatal(err)
					}
				}
				ctx, cancel := context.WithTimeout(ctx, time.Second)
				defer cancel()
				time.Sleep(2 * time.Second)
				for _, err := range tc.errs {
					mustAcquireProbe(t, cb).Complete(ctx, err)
				}
				if got := cb.State(); got != tc.want {
					t.Errorf("the circuit is %v, want %v", got, tc.want)
				}
			})
		})
	}
}
