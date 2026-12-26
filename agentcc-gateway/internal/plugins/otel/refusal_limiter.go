package otel

import (
	"sync"
	"time"
)

// Default cap on spans for requests refused before tracing: 10 a second,
// with a burst of 20.
const (
	defaultRefusalSpansPerSecond = 10
	refusalBurstSeconds          = 2
)

// refusalLimiter is a token bucket over the spans exported for requests
// refused before tracing (the key gate, IP ACL, auth, RBAC). Their callers
// are often unauthenticated, and a key-scanning burst at the default sample
// rate would otherwise fill the export queue and push out spans for real
// traffic. A nil limiter allows every span.
type refusalLimiter struct {
	mu     sync.Mutex
	rate   float64 // tokens per second
	burst  float64
	tokens float64
	last   time.Time
	now    func() time.Time
}

// newRefusalLimiter builds the limiter for refusal_spans_per_second: 0 is
// the default, negative is no cap (nil).
func newRefusalLimiter(perSecond float64) *refusalLimiter {
	if perSecond < 0 {
		return nil
	}
	if perSecond == 0 {
		perSecond = defaultRefusalSpansPerSecond
	}
	burst := perSecond * refusalBurstSeconds
	if burst < 1 {
		burst = 1
	}
	return &refusalLimiter{rate: perSecond, burst: burst, tokens: burst, now: time.Now}
}

// Allow takes a token, reporting whether a refusal span may be exported.
func (l *refusalLimiter) Allow() bool {
	if l == nil {
		return true
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	if !l.last.IsZero() {
		l.tokens += now.Sub(l.last).Seconds() * l.rate
		if l.tokens > l.burst {
			l.tokens = l.burst
		}
	}
	l.last = now
	if l.tokens < 1 {
		return false
	}
	l.tokens--
	return true
}
