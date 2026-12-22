package routing

import (
	"context"
	"errors"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRetryer_HonorsRetryAfterAndNeverStormsNonRetryable4xx(t *testing.T) {
	t.Run("honors Retry-After delta seconds bounded by MaxDelay", func(t *testing.T) {
		r := NewRetryer(config.RetryConfig{
			Enabled:      true,
			MaxRetries:   1,
			InitialDelay: 5 * time.Millisecond,
			MaxDelay:     80 * time.Millisecond,
			Multiplier:   2.0,
		})
		calls := 0
		start := time.Now()
		retries, err := r.Execute(context.Background(), func() error {
			calls++
			if calls == 1 {
				e := models.ErrUpstreamProvider(http.StatusTooManyRequests, "rate limited")
				e.Status = http.StatusTooManyRequests
				e.RetryAfter = "0.06" // 60ms, below 80ms cap
				return e
			}
			return nil
		})
		elapsed := time.Since(start)
		if err != nil || retries != 1 || calls != 2 {
			t.Fatalf("Execute = (%d, %v), calls=%d; want (1, nil), calls=2", retries, err, calls)
		}
		if elapsed < 50*time.Millisecond {
			t.Fatalf("elapsed = %v, expected Retry-After >= 50ms backoff", elapsed)
		}
	})

	t.Run("caps excessive Retry-After at MaxDelay and respects ctx.Done immediately", func(t *testing.T) {
		r := NewRetryer(config.RetryConfig{
			Enabled:      true,
			MaxRetries:   2,
			InitialDelay: 5 * time.Millisecond,
			MaxDelay:     5 * time.Second,
			Multiplier:   2.0,
		})
		ctx, cancel := context.WithTimeout(context.Background(), 40*time.Millisecond)
		defer cancel()
		start := time.Now()
		_, err := r.Execute(ctx, func() error {
			e := models.ErrUpstreamProvider(http.StatusTooManyRequests, "rate limited")
			e.Status = http.StatusTooManyRequests
			e.RetryAfter = "3600" // huge upstream Retry-After
			return e
		})
		elapsed := time.Since(start)
		if err == nil {
			t.Fatal("expected error after context cancellation")
		}
		if elapsed > 250*time.Millisecond {
			t.Fatalf("ctx cancel during Retry-After took %v, expected immediate abort", elapsed)
		}
	})

	t.Run("zero retry storm on 400/401/403/404/422 and provider_busy", func(t *testing.T) {
		r := NewRetryer(config.RetryConfig{
			Enabled:      true,
			MaxRetries:   3,
			InitialDelay: time.Millisecond,
			MaxDelay:     10 * time.Millisecond,
		})
		for _, status := range []int{400, 401, 403, 404, 422} {
			calls := 0
			retries, err := r.Execute(context.Background(), func() error {
				calls++
				return &models.APIError{Status: status, ProviderStatus: status, Type: models.ErrTypeInvalidRequest, Code: "client_error", Message: "bad"}
			})
			if err == nil || retries != 0 || calls != 1 {
				t.Fatalf("status %d: retries=%d calls=%d err=%v, want 0 retries / 1 call", status, retries, calls, err)
			}
		}
		calls := 0
		retries, err := r.Execute(context.Background(), func() error {
			calls++
			return models.ErrProviderBusy("openai")
		})
		if err == nil || retries != 0 || calls != 1 {
			t.Fatalf("provider_busy: retries=%d calls=%d err=%v, want 0 retries / 1 call", retries, calls, err)
		}
	})

	t.Run("honors HTTP-date Retry-After", func(t *testing.T) {
		future := time.Now().UTC().Add(2 * time.Second).Format(http.TimeFormat)
		e := &models.APIError{Status: 429, RetryAfter: future}
		got := retryAfterDelay(e, 5*time.Second)
		if got <= 0 || got > 5*time.Second {
			t.Fatalf("retryAfterDelay(HTTP-date) = %v, want (0, 5s]", got)
		}
	})
}

func TestFailover_StickyPromptCacheAffinityAndCircuitFailoverRace(t *testing.T) {
	cbReg := NewCircuitBreakerRegistry(config.CircuitBreakerConfig{
		Enabled:          true,
		FailureThreshold: 2,
		SuccessThreshold: 1,
		Cooldown:         80 * time.Millisecond,
	}, nil)

	targets := map[string][]RoutingTarget{
		"gpt-5": {
			{ProviderID: "p1", Weight: 1, Healthy: true},
			{ProviderID: "p2", Weight: 1, Healthy: true},
		},
	}
	rr, err := NewStrategy("round-robin")
	if err != nil {
		t.Fatalf("NewStrategy: %v", err)
	}
	router := NewTargetRouter(targets, SkipOpenCircuits(rr, cbReg), nil)
	fo := NewFailover(config.FailoverConfig{
		Enabled:     true,
		MaxAttempts: 2,
	}, router, nil, cbReg)

	// Sticky preference routes consecutively to p2 despite round-robin.
	for i := 0; i < 6; i++ {
		ctx := WithPreferredProvider(context.Background(), "p2")
		res, err := fo.Execute(ctx, "gpt-5", func(_ context.Context, pid, _ string) error {
			if pid != "p2" {
				t.Fatalf("iter %d: got provider %q, want sticky p2", i, pid)
			}
			return nil
		})
		if err != nil || res.ProviderID != "p2" {
			t.Fatalf("iter %d: Execute = (%+v, %v)", i, res, err)
		}
	}

	// Trip p2 circuit breaker -> sticky request seamlessly fails over to p1.
	var p2Calls atomic.Int32
	for i := 0; i < 3; i++ {
		ctx := WithPreferredProvider(context.Background(), "p2")
		res, err := fo.Execute(ctx, "gpt-5", func(_ context.Context, pid, _ string) error {
			if pid == "p2" {
				p2Calls.Add(1)
				return &models.APIError{Status: 502, ProviderStatus: 503, Message: "down"}
			}
			return nil
		})
		if err != nil || res.ProviderID != "p1" {
			t.Fatalf("failover iter %d: Execute = (%+v, %v), want p1", i, res, err)
		}
	}
	// After 2 failures p2's circuit opened, so the 3rd request skipped p2 entirely!
	if got := p2Calls.Load(); got != 2 {
		t.Fatalf("p2 calls = %d, want 2 (3rd call must skip open circuit)", got)
	}

	// Parallel race stress across sticky preference & failover.
	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			pref := "p1"
			if id%2 == 0 {
				pref = "p2"
			}
			for i := 0; i < 20; i++ {
				res, err := fo.Execute(WithPreferredProvider(context.Background(), pref), "gpt-5", func(_ context.Context, pid, _ string) error {
					if pid == "p2" {
						return errors.New("network error")
					}
					return nil
				})
				if err != nil || res.ProviderID != "p1" {
					t.Errorf("concurrent failover failed: res=%+v err=%v", res, err)
					return
				}
			}
		}(g)
	}
	wg.Wait()
}
