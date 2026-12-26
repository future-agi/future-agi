package routing

import (
	"context"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Each try of a call knows whether another one follows its error.
func TestATryKnowsWhetherAnotherFollows(t *testing.T) {
	enabled := NewRetryer(config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Microsecond, MaxDelay: time.Microsecond})
	off := NewRetryer(config.RetryConfig{})
	for _, tc := range []struct {
		name   string
		r      *Retryer
		o      RetryOverrides
		status int
		want   []bool
	}{
		{"two retries", enabled, RetryOverrides{}, 503, []bool{true, true, false}},
		{"an error that is not retried", enabled, RetryOverrides{}, 400, []bool{false}},
		{"one by the request's header", enabled, RetryOverrides{MaxAttempts: 2}, 503, []bool{true, false}},
		{"none by the request's header", enabled, RetryOverrides{MaxAttempts: 1}, 503, []bool{false}},
		{"switched off by the request", enabled, RetryOverrides{Disabled: true}, 503, []bool{false}},
		{"none are set", off, RetryOverrides{}, 503, []bool{false}},
		{"none are set, and the request asks for two tries", off, RetryOverrides{AllowEnable: true, MaxAttempts: 2, DelaySet: true}, 503, []bool{true, false}},
		{"no retryer", nil, RetryOverrides{}, 503, []bool{false}},
	} {
		ctx := WithRetryOverrides(context.Background(), tc.o)
		failed := &models.APIError{Status: tc.status, ProviderStatus: tc.status, Message: "down"}
		var got []bool
		_, _ = tc.r.Execute(ctx, func() error {
			got = append(got, TryFollows(tc.r.TryContext(ctx, len(got)), failed))
			return failed
		})
		if !slices.Equal(got, tc.want) {
			t.Errorf("%s: %v, want %v", tc.name, got, tc.want)
		}
	}
	if TryFollows(context.Background(), models.ErrUpstreamProvider(503, "down")) {
		t.Error("a call that nobody retries is retried")
	}
}
