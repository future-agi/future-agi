package routing

import (
	"context"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The last retry of a call knows that it is, and a call that is not retried has none.
func TestTheLastRetryIsMarked(t *testing.T) {
	enabled := NewRetryer(config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Microsecond, MaxDelay: time.Microsecond})
	off := NewRetryer(config.RetryConfig{})
	for _, tc := range []struct {
		name string
		r    *Retryer
		o    RetryOverrides
		want []bool
	}{
		{"two retries", enabled, RetryOverrides{}, []bool{false, false, true}},
		{"one by the request's header", enabled, RetryOverrides{MaxAttempts: 2}, []bool{false, true}},
		{"none by the request's header", enabled, RetryOverrides{Disabled: true}, []bool{false}},
		{"none are set", off, RetryOverrides{}, []bool{false}},
		{"none are set, and the request asks for two tries", off, RetryOverrides{AllowEnable: true, MaxAttempts: 2, DelaySet: true}, []bool{false, true}},
		{"no retryer", nil, RetryOverrides{}, []bool{false}},
	} {
		ctx := WithRetryOverrides(context.Background(), tc.o)
		var got []bool
		_, _ = tc.r.Execute(ctx, func() error {
			got = append(got, LastTry(tc.r.TryContext(ctx, len(got))))
			return models.ErrUpstreamProvider(503, "down")
		})
		if !slices.Equal(got, tc.want) {
			t.Errorf("%s: %v, want %v", tc.name, got, tc.want)
		}
	}
}
