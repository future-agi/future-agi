package redisstate

import (
	"testing"
	"time"
)

// A lease nobody releases (a pod that died mid-request) frees its slot when
// its TTL ends.
func TestRateLimitLeaseExpiresAfterTTL(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()
	rl := NewRateLimiter(client, &mockLocalLimiter{}, "test:lease:"+t.Name()+":")
	key := "org:o:key:k:parallel"
	defer client.Redis().Del(t.Context(), rl.prefix+key)

	if ok, _ := rl.Acquire(key, "a", 1, 300*time.Millisecond); !ok {
		t.Fatal("first lease refused")
	}
	if ok, _ := rl.Acquire(key, "b", 1, 300*time.Millisecond); ok {
		t.Fatal("second lease granted over the limit of 1")
	}
	time.Sleep(450 * time.Millisecond)
	if ok, _ := rl.Acquire(key, "c", 1, 300*time.Millisecond); !ok {
		t.Fatal("lease not freed after its TTL")
	}
	rl.Release(key, "c", false)
	if ok, _ := rl.Acquire(key, "d", 1, time.Minute); !ok {
		t.Fatal("lease not freed by Release")
	}
}
