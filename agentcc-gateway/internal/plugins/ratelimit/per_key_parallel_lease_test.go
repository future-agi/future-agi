package ratelimit

import (
	"testing"
	"time"
)

// An unreleased in-memory lease frees its slot when its TTL ends.
func TestLocalLeaseExpiresAfterTTL(t *testing.T) {
	r := NewRateLimiter()
	defer r.Stop()
	if ok, _ := r.Acquire("k", "a", 1, 50*time.Millisecond); !ok {
		t.Fatal("first lease refused")
	}
	if ok, _ := r.Acquire("k", "b", 1, 50*time.Millisecond); ok {
		t.Fatal("second lease granted over the limit of 1")
	}
	time.Sleep(80 * time.Millisecond)
	if ok, _ := r.Acquire("k", "c", 1, time.Minute); !ok {
		t.Fatal("lease not freed after its TTL")
	}
	r.Release("k", "c", true)
	if ok, _ := r.Acquire("k", "d", 1, time.Minute); !ok {
		t.Fatal("lease not freed by Release")
	}
}
