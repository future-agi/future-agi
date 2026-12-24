package routing

import (
	"context"
	"errors"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Request-level retry headers. They tune the retries of one
// request without an org config edit, and can only tighten the org's
// setting: a request never gets more tries per target than the org allows,
// and never gets retries when the org has none.
const (
	// HeaderMaxAttempts is the tries per target, the first call included
	// (Cloudflare's cf-aig-max-attempts meaning): 1 to 5, and never more
	// than the org's own (its max_retries + 1).
	HeaderMaxAttempts = "x-agentcc-max-attempts"
	// HeaderRetryDelayMs is the delay before the first retry, in
	// milliseconds: 0 to 60,000.
	HeaderRetryDelayMs = "x-agentcc-retry-delay-ms"
	// HeaderBackoff is how the delay grows from one retry to the next:
	// constant, linear or exponential.
	HeaderBackoff = "x-agentcc-backoff"

	// ErrCodeInvalidRetryHeader is the 400 for a malformed retry header;
	// the error's param names the header.
	ErrCodeInvalidRetryHeader = "invalid_retry_header"

	// MaxAttemptsOverrideLimit is the most x-agentcc-max-attempts accepts.
	MaxAttemptsOverrideLimit = 5
	// MaxRetryDelayOverride bounds x-agentcc-retry-delay-ms, and every
	// delay of a schedule the request chose.
	MaxRetryDelayOverride = 60 * time.Second
)

// The canonical forms of the header names, computed once: canonicalizing a
// lowercase name on every request allocates, and the request header map's
// keys are already canonical.
var (
	canonMaxAttempts  = http.CanonicalHeaderKey(HeaderMaxAttempts)
	canonRetryDelayMs = http.CanonicalHeaderKey(HeaderRetryDelayMs)
	canonBackoff      = http.CanonicalHeaderKey(HeaderBackoff)
)

// Backoff is a retry delay curve a request can choose.
type Backoff string

const (
	BackoffConstant    Backoff = "constant"    // every retry waits the delay
	BackoffLinear      Backoff = "linear"      // retry k waits delay × k
	BackoffExponential Backoff = "exponential" // retry k waits delay × multiplier^(k-1)
)

// RetryOverrides are one request's retry headers and x-agentcc-config retry
// section. The zero value overrides nothing.
type RetryOverrides struct {
	MaxAttempts    int // 0: the org's
	Delay          time.Duration
	DelaySet       bool    // Delay was sent; a delay of 0 retries at once
	Backoff        Backoff // "": the org's
	Disabled       bool    // true when x-agentcc-config retry.enabled is false
	AllowEnable    bool    // true when x-agentcc-config retry may run without an org retryer
	MaxDelay       time.Duration
	MaxDelaySet    bool
	Multiplier     float64
	OnStatusCodes  []int
	StatusCodesSet bool
	OnTimeout      *bool
}

// IsZero reports whether o overrides nothing.
func (o RetryOverrides) IsZero() bool {
	return o.MaxAttempts == 0 && !o.DelaySet && o.Backoff == "" &&
		!o.Disabled && !o.AllowEnable && !o.MaxDelaySet &&
		o.Multiplier == 0 && !o.StatusCodesSet && o.OnTimeout == nil
}

// customSchedule reports whether o chooses the delays itself.
func (o RetryOverrides) customSchedule() bool {
	return o.DelaySet || o.Backoff != "" || o.MaxDelaySet || o.Multiplier > 0
}

// MergeRequestRetryConfig merges the structured retry section of
// x-agentcc-config into base (the parsed x-agentcc-* retry headers).
// Explicit retry headers in base win over the section's values.
// When allowEnable is true (the org did not explicitly disable retries),
// a non-disabled retry section may run bounded retries even without an
// org-level retry policy.
func MergeRequestRetryConfig(base RetryOverrides, cfg *models.RequestRetryConfig, allowEnable bool) RetryOverrides {
	if cfg == nil {
		return base
	}
	out := base
	if cfg.Enabled != nil && !*cfg.Enabled {
		if out.MaxAttempts == 0 {
			out.Disabled = true
		}
		return out
	}
	if out.MaxAttempts == 0 {
		if cfg.MaxRetries != nil {
			out.MaxAttempts = *cfg.MaxRetries + 1
		} else if cfg.MaxAttempts != nil {
			out.MaxAttempts = *cfg.MaxAttempts
		}
	}
	if !out.DelaySet && cfg.InitialDelaySet {
		out.Delay = cfg.InitialDelay
		out.DelaySet = true
	}
	if out.Backoff == "" && cfg.Backoff != "" {
		out.Backoff = Backoff(cfg.Backoff)
	}
	if cfg.MaxDelaySet {
		out.MaxDelay = cfg.MaxDelay
		out.MaxDelaySet = true
	}
	if cfg.Multiplier > 0 {
		out.Multiplier = cfg.Multiplier
	}
	if cfg.StatusCodesSet {
		out.OnStatusCodes = cfg.OnStatusCodes
		out.StatusCodesSet = true
	}
	if cfg.OnTimeout != nil {
		out.OnTimeout = cfg.OnTimeout
	}
	if allowEnable {
		out.AllowEnable = true
	}
	return out
}

// requestConfigRetryer builds a bounded retryer for a request whose
// x-agentcc-config retry section asked for retries when no org retryer is
// configured.
func requestConfigRetryer(o RetryOverrides) *Retryer {
	maxRetries := 2
	if o.MaxAttempts > 1 {
		maxRetries = o.MaxAttempts - 1
	}
	if maxRetries > MaxAttemptsOverrideLimit-1 {
		maxRetries = MaxAttemptsOverrideLimit - 1
	}
	cfg := config.RetryConfig{
		Enabled:       true,
		MaxRetries:    maxRetries,
		InitialDelay:  500 * time.Millisecond,
		MaxDelay:      10 * time.Second,
		Multiplier:    2.0,
		OnStatusCodes: DefaultRetryStatusCodes,
	}
	if o.StatusCodesSet {
		cfg.OnStatusCodes = o.OnStatusCodes
	}
	if o.OnTimeout != nil {
		cfg.OnTimeout = *o.OnTimeout
	}
	return NewRetryer(cfg)
}

// ParseRetryOverrides reads the retry headers of a request. A header that is
// sent but malformed or out of range is a 400 invalid_retry_header naming it:
// a value the gateway would otherwise ignore is refused.
func ParseRetryOverrides(h http.Header) (RetryOverrides, *models.APIError) {
	var o RetryOverrides
	if v, ok := headerValue(h, canonMaxAttempts); ok {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > MaxAttemptsOverrideLimit {
			return RetryOverrides{}, invalidRetryHeader(HeaderMaxAttempts, "must be an integer from 1 to 5")
		}
		o.MaxAttempts = n
	}
	if v, ok := headerValue(h, canonRetryDelayMs); ok {
		ms, err := strconv.Atoi(v)
		if err != nil || ms < 0 || ms > int(MaxRetryDelayOverride/time.Millisecond) {
			return RetryOverrides{}, invalidRetryHeader(HeaderRetryDelayMs, "must be an integer from 0 to 60000")
		}
		o.Delay, o.DelaySet = time.Duration(ms)*time.Millisecond, true
	}
	if v, ok := headerValue(h, canonBackoff); ok {
		switch b := Backoff(strings.ToLower(v)); b {
		case BackoffConstant, BackoffLinear, BackoffExponential:
			o.Backoff = b
		default:
			return RetryOverrides{}, invalidRetryHeader(HeaderBackoff, "must be constant, linear or exponential")
		}
	}
	return o, nil
}

// headerValue is h's trimmed value for the canonical header name, and
// whether the header was sent at all (an empty value counts as sent).
func headerValue(h http.Header, canonical string) (string, bool) {
	vs, ok := h[canonical]
	if !ok || len(vs) == 0 {
		return "", false
	}
	return strings.TrimSpace(vs[0]), true
}

func invalidRetryHeader(header, reason string) *models.APIError {
	param := header
	apiErr := models.ErrBadRequest(ErrCodeInvalidRetryHeader, header+" "+reason)
	apiErr.Param = &param
	return apiErr
}

type retryOverridesKey struct{}

// WithRetryOverrides returns ctx carrying o, for every retry loop the
// request runs under it. Zero overrides return ctx unchanged.
func WithRetryOverrides(ctx context.Context, o RetryOverrides) context.Context {
	if o.IsZero() {
		return ctx
	}
	return context.WithValue(ctx, retryOverridesKey{}, o)
}

// RetryOverridesFromContext returns the overrides WithRetryOverrides put on
// ctx, if any.
func RetryOverridesFromContext(ctx context.Context) (RetryOverrides, bool) {
	if ctx == nil {
		return RetryOverrides{}, false
	}
	o, ok := ctx.Value(retryOverridesKey{}).(RetryOverrides)
	return o, ok
}

// retryPlan is one run's retry schedule: the org's settings tightened by
// the request's overrides. A value, so planning costs no allocation.
type retryPlan struct {
	r         *Retryer
	retries   int // retries after the first try
	overrides RetryOverrides
}

// planFor is r's schedule under o. r must be enabled.
func (r *Retryer) planFor(o RetryOverrides) retryPlan {
	p := retryPlan{r: r, retries: r.cfg.MaxRetries, overrides: o}
	if o.MaxAttempts > 0 && o.MaxAttempts-1 < p.retries {
		p.retries = o.MaxAttempts - 1
	}
	return p
}

// delay is the wait before retry n+1 (n counts from 0). Without a delay or
// backoff override it is the org's jittered exponential schedule. With one
// it is the request's own deterministic curve, starting at its delay (else
// the org's initial delay), growing by the request's or org's multiplier
// when exponential, and capped at the request's max_delay (if set) and
// MaxRetryDelayOverride rather than the org's max_delay, so a header value
// within its own bound is never cut short.
func (p retryPlan) delay(n int) time.Duration {
	if !p.overrides.customSchedule() {
		return p.r.backoff(n)
	}
	base := p.r.cfg.InitialDelay
	if p.overrides.DelaySet {
		base = p.overrides.Delay
	}
	mult := p.r.cfg.Multiplier
	if p.overrides.Multiplier > 0 {
		mult = p.overrides.Multiplier
	}
	var d float64
	switch p.overrides.Backoff {
	case BackoffConstant:
		d = float64(base)
	case BackoffLinear:
		d = float64(base) * float64(n+1)
	default: // exponential, the org's own curve
		d = float64(base) * math.Pow(mult, float64(n))
	}
	capDelay := MaxRetryDelayOverride
	if p.overrides.MaxDelaySet && p.overrides.MaxDelay < capDelay {
		capDelay = p.overrides.MaxDelay
	}
	if d > float64(capDelay) {
		return capDelay
	}
	if d < 0 {
		return 0
	}
	return time.Duration(d)
}

// delayFor computes the retry delay before attempt n+1, honoring any upstream
// Retry-After hint on lastErr (bounded by the plan's max delay) so the gateway
// backs off cleanly instead of causing retry storms on 429/503 responses.
func (p retryPlan) delayFor(n int, lastErr error) time.Duration {
	d := p.delay(n)
	capDelay := p.r.cfg.MaxDelay
	if p.overrides.customSchedule() {
		capDelay = MaxRetryDelayOverride
		if p.overrides.MaxDelaySet && p.overrides.MaxDelay < capDelay {
			capDelay = p.overrides.MaxDelay
		}
	}
	if ra := retryAfterDelay(lastErr, capDelay); ra > d {
		return ra
	}
	return d
}

// shouldRetry evaluates whether err is retryable under p's overrides (if
// on_status_codes or on_timeout was set in x-agentcc-config) else r's policy.
func (p retryPlan) shouldRetry(err error) bool {
	if err == nil || DispatchRejection(err) != nil || IsHopSkipped(err) || models.IsProviderBusy(err) || models.IsGatewayRateLimit(err) || IsGatewayToolRefusal(err) {
		return false
	}
	if p.overrides.StatusCodesSet || p.overrides.OnTimeout != nil {
		if p.overrides.StatusCodesSet {
			if MatchesStatusCode(p.overrides.OnStatusCodes, err) {
				return true
			}
		} else {
			var apiErr *models.APIError
			if errors.As(err, &apiErr) && matchesStatus(p.r.codes, apiErr) {
				return true
			}
		}
		onTimeout := p.r.cfg.OnTimeout
		if p.overrides.OnTimeout != nil {
			onTimeout = *p.overrides.OnTimeout
		}
		return onTimeout && isProviderTimeout(err)
	}
	return p.r.ShouldRetry(err)
}
