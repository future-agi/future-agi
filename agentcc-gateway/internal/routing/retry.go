package routing

import (
	"context"
	"errors"
	"math"
	"math/rand"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DefaultRetryStatusCodes are HTTP status codes that trigger retry.
var DefaultRetryStatusCodes = []int{429, 500, 502, 503, 504}

// Retryer retries a function call with exponential backoff and jitter.
type Retryer struct {
	cfg   config.RetryConfig
	codes map[int]bool
}

// NewRetryer creates a retryer from config.
func NewRetryer(cfg config.RetryConfig) *Retryer {
	if cfg.MaxRetries <= 0 {
		cfg.MaxRetries = 2
	}
	if cfg.InitialDelay <= 0 {
		cfg.InitialDelay = 500 * time.Millisecond
	}
	if cfg.MaxDelay <= 0 {
		cfg.MaxDelay = 10 * time.Second
	}
	if cfg.Multiplier <= 0 {
		cfg.Multiplier = 2.0
	}
	if len(cfg.OnStatusCodes) == 0 {
		cfg.OnStatusCodes = DefaultRetryStatusCodes
	}

	codes := make(map[int]bool, len(cfg.OnStatusCodes))
	for _, c := range cfg.OnStatusCodes {
		codes[c] = true
	}

	return &Retryer{
		cfg:   cfg,
		codes: codes,
	}
}

// IsEnabled returns true if retry is enabled.
func (r *Retryer) IsEnabled() bool {
	return r != nil && r.cfg.Enabled
}

// ShouldRetry returns true if the error is retryable: its status or its
// provider's own status is in the retry list (contract K5: a list naming 503
// matches an upstream 503 the gateway answers as 502), or it is a provider
// timeout and on_timeout is set. A fallback hop the gateway refused
// (ErrHopSkipped) never is: retrying it would run its admission, and take
// its hold, again. Nor is a provider_busy refusal: a retry on the same entry
// would wait out its queue again; failover may still move to another target.
// IsGatewayToolRefusal reports a 400 the gateway raised itself before any
// upstream call because the request's tool settings cannot be carried.
func IsGatewayToolRefusal(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr.Status == 400 && apiErr.IsToolRefusal()
}

// LacksTool reports a refusal that holds for the one provider that was asked
// (models.ErrProviderLacksTool): the next model or target is tried.
func LacksTool(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr.LacksTool()
}

func (r *Retryer) ShouldRetry(err error) bool {
	if err == nil || DispatchRejection(err) != nil || IsHopSkipped(err) || models.IsProviderBusy(err) || models.IsGatewayRateLimit(err) || IsGatewayToolRefusal(err) {
		return false
	}

	var apiErr *models.APIError
	if errors.As(err, &apiErr) && matchesStatus(r.codes, apiErr) {
		return true
	}
	return r.cfg.OnTimeout && isProviderTimeout(err)
}

// Execute runs fn with retry logic. Returns the number of retries performed and the final error.
// retries=0 means the first call succeeded (or failed with a non-retryable error).
func (r *Retryer) Execute(ctx context.Context, fn func() error) (int, error) {
	return r.ExecuteObserved(ctx, fn, nil)
}

// ExecuteObserved is Execute that reports every try to onTry as it ends: n is
// the try's number (0 for the first call), err its result. onTry may be nil.
// A retryer that is nil or disabled makes one try. The request's retry
// headers, when ctx carries them (WithRetryOverrides), tighten the number of
// tries and may choose the delays; they never add tries.
func (r *Retryer) ExecuteObserved(ctx context.Context, fn func() error, onTry func(n int, err error)) (int, error) {
	try := func(n int) error {
		err := fn()
		if onTry != nil {
			onTry(n, err)
		}
		return err
	}
	plan, retries := r.planIn(ctx)
	if !retries {
		return 0, try(0)
	}
	var lastErr error
	for attempt := 0; attempt <= plan.retries; attempt++ {
		if attempt > 0 {
			delay := plan.delayFor(attempt-1, lastErr)
			if movesOn(ctx, lastErr) {
				delay = plan.delay(attempt - 1)
			}
			if delay > 0 {
				timer := time.NewTimer(delay)
				select {
				case <-timer.C:
				case <-ctx.Done():
					timer.Stop()
					if lastErr != nil {
						return attempt, lastErr
					}
					return attempt, ctx.Err()
				}
			} else if ctx.Err() != nil {
				if lastErr != nil {
					return attempt, lastErr
				}
				return attempt, ctx.Err()
			}
		}

		err := try(attempt)
		if err == nil {
			return attempt, nil
		}

		lastErr = err
		if !plan.shouldRetry(err) {
			return attempt, err
		}
	}

	return plan.retries, lastErr
}

// planIn is the plan of a call in ctx, whose retry headers tighten r's; retries is
// false when the call gets one try.
func (r *Retryer) planIn(ctx context.Context) (plan retryPlan, retries bool) {
	overrides, _ := RetryOverridesFromContext(ctx)
	if overrides.Disabled {
		return retryPlan{}, false
	}
	if !r.IsEnabled() {
		if !overrides.AllowEnable || overrides.MaxAttempts == 1 {
			return retryPlan{}, false
		}
		r = requestConfigRetryer(overrides)
	}
	return r.planFor(overrides), true
}

type nextTryKey struct{}

// TryContext is ctx for try n (0 for the first) of a call that r executes in ctx. It
// says which errors another try follows (TryFollows).
func (r *Retryer) TryContext(ctx context.Context, n int) context.Context {
	again := func(error) bool { return false }
	if plan, retries := r.planIn(ctx); retries && n < plan.retries {
		again = plan.shouldRetry
	}
	return context.WithValue(ctx, nextTryKey{}, again)
}

// TryFollows reports whether err, which ended the try that ctx is for, is followed by
// another one.
func TryFollows(ctx context.Context, err error) bool {
	again, _ := ctx.Value(nextTryKey{}).(func(error) bool)
	return again != nil && again(err)
}

type moveOnKey struct{}

// WithMoveOn is ctx for a run whose retries do not wait as long as a refusing
// provider asks (Retry-After) when something else can take the request after them:
// they keep to their own schedule, and the request moves on. after says of an error
// whether that is so beside the targets a Failover still has, which it knows itself.
func WithMoveOn(ctx context.Context, after func(error) bool) context.Context {
	return context.WithValue(ctx, moveOnKey{}, after)
}

func moveOn(ctx context.Context) func(error) bool {
	after, _ := ctx.Value(moveOnKey{}).(func(error) bool)
	return after
}

func movesOn(ctx context.Context, err error) bool {
	after := moveOn(ctx)
	return after != nil && after(err)
}

// retryAfterDelay extracts a bounded wait duration from an APIError's
// Retry-After hint (integer seconds or HTTP-date), returning 0 when absent,
// invalid, or in the past.
func retryAfterDelay(err error, capDelay time.Duration) time.Duration {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return 0
	}
	var d time.Duration
	switch {
	case apiErr.RetryAfterSec > 0:
		d = time.Duration(apiErr.RetryAfterSec) * time.Second
	case apiErr.RetryAfter != "":
		raw := strings.TrimSpace(apiErr.RetryAfter)
		if secs, parseErr := strconv.Atoi(raw); parseErr == nil && secs > 0 {
			d = time.Duration(secs) * time.Second
		} else if secsF, parseErr := strconv.ParseFloat(raw, 64); parseErr == nil && !math.IsNaN(secsF) && !math.IsInf(secsF, 0) && secsF > 0 {
			d = time.Duration(secsF * float64(time.Second))
		} else if t, parseErr := http.ParseTime(raw); parseErr == nil {
			if delta := time.Until(t); delta > 0 {
				d = delta
			}
		}
	}
	if d <= 0 {
		return 0
	}
	if capDelay > 0 && d > capDelay {
		return capDelay
	}
	return d
}

// backoff calculates the delay for a given retry attempt using full jitter.
func (r *Retryer) backoff(attempt int) time.Duration {
	delay := float64(r.cfg.InitialDelay) * math.Pow(r.cfg.Multiplier, float64(attempt))
	if delay > float64(r.cfg.MaxDelay) {
		delay = float64(r.cfg.MaxDelay)
	}
	if delay <= 0 {
		return 0
	}
	// Full jitter: random in [0, delay)
	return time.Duration(rand.Int63n(int64(delay)))
}
