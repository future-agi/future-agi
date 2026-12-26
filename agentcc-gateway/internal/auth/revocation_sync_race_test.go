package auth

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestActiveWithRevocationSurvivesConcurrentKeySync(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	rawKey := "fi_test_sync_race_key_1234567890"
	keyHash := HashKey(rawKey)
	syncEntry := SyncedKey{
		ID:      "key-race-1",
		KeyHash: keyHash,
		Name:    "race-test",
	}
	ks.syncFromList([]SyncedKey{syncEntry}, time.Now())
	ks.SetRevocationIdentityCheck(func(_ context.Context, _ string, _ string) (bool, error) {
		time.Sleep(100 * time.Microsecond)
		return false, nil
	})

	done := make(chan struct{})
	var nilCount atomic.Int64
	var errCount atomic.Int64

	var syncWG sync.WaitGroup
	syncWG.Add(1)
	go func() {
		defer syncWG.Done()
		ticker := time.NewTicker(5 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-ticker.C:
				ks.syncFromList([]SyncedKey{syncEntry}, time.Now())
			}
		}
	}()

	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 60; i++ {
				k, _, err := ks.activeWithRevocationCtx(context.Background(), keyHash, false)
				if err != nil {
					errCount.Add(1)
				}
				if k == nil {
					nilCount.Add(1)
				}
			}
		}()
	}
	wg.Wait()
	close(done)
	syncWG.Wait()

	if got := nilCount.Load(); got != 0 {
		t.Fatalf("got %d nil key lookups across concurrent key syncs, want 0", got)
	}
	if got := errCount.Load(); got != 0 {
		t.Fatalf("got %d unexpected errors across concurrent key syncs, want 0", got)
	}
}

func TestActiveWithRevocationDeadlineReturnsStoreUnavailable(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	keyHash := HashKey("fi_test_deadline_key_1234567890")
	ks.syncFromList([]SyncedKey{{ID: "key-exp-1", KeyHash: keyHash, Name: "exp-test"}}, time.Now())
	ks.SetRevocationIdentityCheck(func(ctx context.Context, _ string, _ string) (bool, error) {
		<-ctx.Done()
		return false, nil
	})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Millisecond)
	defer cancel()
	k, _, err := ks.activeWithRevocationCtx(ctx, keyHash, false)
	if k != nil {
		t.Fatalf("expected nil key on expired deadline, got %v", k)
	}
	if !errors.Is(err, ErrAuthStoreUnavailable) {
		t.Fatalf("expected ErrAuthStoreUnavailable on expired deadline, got %v", err)
	}
}
