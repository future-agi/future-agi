package routing

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRetryOverrides_LocalRefusalsNeverRetried(t *testing.T) {
	retryer := NewRetryer(config.RetryConfig{
		Enabled:       true,
		MaxRetries:    2,
		InitialDelay:  time.Millisecond,
		MaxDelay:      5 * time.Millisecond,
		OnStatusCodes: []int{429, 503},
	})
	onTimeout := true
	ctx := WithRetryOverrides(context.Background(), RetryOverrides{
		StatusCodesSet: true,
		OnStatusCodes:  []int{http.StatusBadRequest, http.StatusTooManyRequests, http.StatusServiceUnavailable},
		OnTimeout:      &onTimeout,
	})

	localRateLimit := &models.APIError{
		Status:  http.StatusTooManyRequests,
		Code:    "rate_limit_exceeded",
		Message: "local limit",
		Headers: map[string]string{"x-agentcc-ratelimit-scope": "org"},
	}
	dispatchRejected := RejectDispatch(&models.APIError{
		Status:  http.StatusServiceUnavailable,
		Code:    "service_unavailable",
		Message: "dispatch rejected",
	})
	toolRefusal := models.ErrToolRefusal("invalid_tool_choice", "tool choice refused")

	cases := []struct {
		name string
		err  error
	}{
		{"dispatch_rejection_503", dispatchRejected},
		{"local_gateway_rate_limit_429", localRateLimit},
		{"local_gateway_tool_refusal_400", toolRefusal},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			retries, err := retryer.Execute(ctx, func() error {
				calls++
				return tc.err
			})
			if calls != 1 || retries != 0 {
				t.Fatalf("calls = %d, retries = %d (err=%v); want 1 call and 0 retries", calls, retries, err)
			}
		})
	}

	t.Run("upstream_429_still_retried_under_overrides", func(t *testing.T) {
		upstream429 := &models.APIError{
			Status:         http.StatusTooManyRequests,
			UpstreamStatus: http.StatusTooManyRequests,
			Code:           "rate_limit_exceeded",
			Message:        "upstream limit",
		}
		calls := 0
		retries, _ := retryer.Execute(ctx, func() error {
			calls++
			if calls == 1 {
				return upstream429
			}
			return nil
		})
		if calls != 2 || retries != 1 {
			t.Fatalf("calls = %d, retries = %d; want 2 calls and 1 retry for upstream 429", calls, retries)
		}
	})
}
