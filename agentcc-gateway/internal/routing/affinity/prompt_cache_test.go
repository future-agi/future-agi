package affinity

import (
	"fmt"
	"sync"
	"testing"
	"time"
)

func TestPromptCacheStore_StickyTTLAndConcurrency(t *testing.T) {
	now := time.Date(2026, 12, 5, 12, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	clock := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return now
	}
	store := NewPromptCacheStore(128, 10*time.Minute, clock)

	store.Set("org-a", "gpt-5", "cache-1", "openai-east")
	if got, ok := store.Get("org-a", "gpt-5", "cache-1"); !ok || got != "openai-east" {
		t.Fatalf("Get = (%q, %v), want (openai-east, true)", got, ok)
	}
	// Tenant isolation: another org with the same prompt_cache_key does not see org-a's pin.
	if got, ok := store.Get("org-b", "gpt-5", "cache-1"); ok {
		t.Fatalf("cross-tenant leak: org-b got %q", got)
	}
	// Failover overwrite updates pin atomically.
	store.Set("org-a", "gpt-5", "cache-1", "openai-west")
	if got, ok := store.Get("org-a", "gpt-5", "cache-1"); !ok || got != "openai-west" {
		t.Fatalf("updated Get = (%q, %v), want (openai-west, true)", got, ok)
	}
	// Expiry evicts pin cleanly.
	mu.Lock()
	now = now.Add(11 * time.Minute)
	mu.Unlock()
	if got, ok := store.Get("org-a", "gpt-5", "cache-1"); ok {
		t.Fatalf("expired key still returned %q", got)
	}

	// Parallel burst under -race.
	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 0; i < 50; i++ {
				k := fmt.Sprintf("key-%d", (id+i)%32)
				store.Set("org-a", "gpt-5", k, fmt.Sprintf("p-%d", id%3))
				_, _ = store.Get("org-a", "gpt-5", k)
				if i%10 == 0 {
					store.Delete("org-a", "gpt-5", k)
				}
			}
		}(g)
	}
	wg.Wait()
}
