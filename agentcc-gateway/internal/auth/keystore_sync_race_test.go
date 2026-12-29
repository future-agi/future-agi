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

func TestKeyStore_AuthenticateContextSurvivesConcurrentSync(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	rawKey := "sk-agentcc-sync-race-key-0001"
	synced := []SyncedKey{{
		ID:        "key_sync_1",
		KeyHash:   HashKey(rawKey),
		KeyPrefix: "sk-agentcc...",
		Name:      "race-key",
		Owner:     "org-1",
	}}
	ks.SyncFromHashes(synced)

	// Simulate an external revocation check that pauses briefly so requests span SyncFromHashes.
	ks.SetRevocationChecker(func(ctx context.Context, key *APIKey) (bool, error) {
		time.Sleep(200 * time.Microsecond)
		return false, nil
	})

	stop := make(chan struct{})
	var syncWG sync.WaitGroup
	syncWG.Add(1)
	go func() {
		defer syncWG.Done()
		for {
			select {
			case <-stop:
				return
			default:
				ks.SyncFromHashes(synced)
			}
		}
	}()

	var failures atomic.Int64
	var authWG sync.WaitGroup
	for range 12 {
		authWG.Add(1)
		go func() {
			defer authWG.Done()
			for range 150 {
				key, err := ks.AuthenticateContext(context.Background(), rawKey)
				if err != nil || key == nil {
					failures.Add(1)
				}
			}
		}()
	}
	authWG.Wait()
	close(stop)
	syncWG.Wait()

	if failures.Load() != 0 {
		t.Fatalf("expected 0 false auth failures across concurrent SyncFromHashes, got %d", failures.Load())
	}
}

func TestKeyStore_RevocationStoreErrorReturnsUnavailable(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{{Key: "sk-valid-key-1234", Name: "valid"}},
	})
	ks.SetRevocationChecker(func(ctx context.Context, key *APIKey) (bool, error) {
		return false, errors.New("redis circuit open")
	})

	key, err := ks.AuthenticateContext(context.Background(), "sk-valid-key-1234")
	if key != nil {
		t.Fatalf("expected fail-closed nil key on revocation store error, got %v", key)
	}
	if !errors.Is(err, ErrAuthStoreUnavailable) {
		t.Fatalf("expected ErrAuthStoreUnavailable, got %v", err)
	}
}
