// Package ratelimit recognizes upstream HTTP throttling without retaining
// vendor bodies, URLs or headers. It does not schedule or perform retries.
package ratelimit

import (
	"net/http"
	"strings"
	"time"
)

const (
	Code             = "upstream_rate_limited"
	Message          = "The upstream connector is rate limited. Try again later."
	MaxRetryAfterSec = 3600
)

// Error is the sanitized, transport-independent upstream failure. Zero means
// that no usable retry hint was supplied, not that a retry should be immediate.
type Error struct{ RetryAfterSec int }

func (*Error) Error() string { return Message + " [" + Code + "]" }

// IsResponse recognizes 429, or 503 carrying Retry-After (even when malformed).
func IsResponse(status int, header http.Header) bool {
	return status == http.StatusTooManyRequests || (status == http.StatusServiceUnavailable && header.Get("Retry-After") != "")
}

func FromResponse(status int, header http.Header) *Error {
	if !IsResponse(status, header) {
		return nil
	}
	return &Error{RetryAfterSec: retryAfter(header.Get("Retry-After"), time.Now())}
}

func retryAfter(value string, now time.Time) int {
	value = strings.TrimSpace(value)
	if value == "" {
		return 0
	}
	// Accumulate with saturation, but validate every digit even after the cap.
	// This also accepts arbitrarily large valid delta-seconds without overflow.
	seconds, digits := 0, true
	for _, c := range value {
		if c < '0' || c > '9' {
			digits = false
			break
		}
		seconds = min(MaxRetryAfterSec, seconds*10+int(c-'0'))
	}
	if digits {
		return max(1, seconds)
	}
	date, err := http.ParseTime(value)
	if err != nil {
		return 0
	}
	delta := date.Sub(now)
	if delta <= time.Second {
		return 1
	}
	if delta >= MaxRetryAfterSec*time.Second {
		return MaxRetryAfterSec
	}
	// Round up so the advertised instant is not retried before it arrives.
	return int((delta + time.Second - 1) / time.Second)
}
