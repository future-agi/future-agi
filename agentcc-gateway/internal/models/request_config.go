package models

import (
	"context"
	"time"
)

// RequestConfig holds the per-request retry, fallback and mirror sections
// parsed from the x-agentcc-config header by middleware.RequestID.
// Nil when the request carries none of those sections.
type RequestConfig struct {
	Retry    *RequestRetryConfig
	Fallback *RequestFallbackConfig
	Mirror   *RequestMirrorConfig
}

// RequestRetryConfig holds the retry section of x-agentcc-config.
type RequestRetryConfig struct {
	Enabled         *bool
	MaxRetries      *int // retries after the first attempt (0..4)
	MaxAttempts     *int // total tries including the first attempt (1..5)
	InitialDelay    time.Duration
	InitialDelaySet bool
	MaxDelay        time.Duration
	MaxDelaySet     bool
	Backoff         string // "constant", "linear", "exponential"
	Multiplier      float64
	OnStatusCodes   []int
	StatusCodesSet  bool
	OnTimeout       *bool
}

// RequestFallbackTarget is one entry in fallback.targets or fallback.models.
type RequestFallbackTarget struct {
	Provider string
	Model    string
}

// RequestFallbackConfig holds the fallback section of x-agentcc-config.
type RequestFallbackConfig struct {
	Enabled        *bool
	Targets        []RequestFallbackTarget
	TargetsSet     bool
	OnStatusCodes  []int
	StatusCodesSet bool
	OnTimeout      *bool
}

// RequestMirrorRule is one mirror rule parsed from the mirror section of
// x-agentcc-config.
type RequestMirrorRule struct {
	SourceModel    string
	TargetProvider string
	TargetModel    string
	SampleRate     float64
	SampleRateSet  bool
	ExperimentID   string
}

// RequestMirrorConfig holds the mirror section of x-agentcc-config.
type RequestMirrorConfig struct {
	Enabled       *bool
	SampleRate    float64
	SampleRateSet bool
	Rules         []RequestMirrorRule
}

type requestConfigKey struct{}

// WithRequestConfig attaches cfg to ctx. A nil cfg returns ctx unchanged
// without allocating.
func WithRequestConfig(ctx context.Context, cfg *RequestConfig) context.Context {
	if cfg == nil {
		return ctx
	}
	return context.WithValue(ctx, requestConfigKey{}, cfg)
}

// RequestConfigFromContext returns the RequestConfig attached by
// WithRequestConfig, or nil when none was set.
func RequestConfigFromContext(ctx context.Context) *RequestConfig {
	if ctx == nil {
		return nil
	}
	cfg, _ := ctx.Value(requestConfigKey{}).(*RequestConfig)
	return cfg
}
