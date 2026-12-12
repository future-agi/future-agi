package auth

import (
	"fmt"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestAuthenticateDoesNotRaceAKeyUpdate(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	key, raw := ks.Create("initial", "initial", []string{"model"}, []string{"provider"}, map[string]string{"label": "initial"})
	start := make(chan struct{})
	var wg sync.WaitGroup
	for worker := 0; worker < 8; worker++ {
		wg.Add(1)
		go func(writer bool) {
			defer wg.Done()
			<-start
			for i := 0; i < 500; i++ {
				if writer {
					value := fmt.Sprint(i)
					if _, err := ks.Update(key.ID, &value, &value, []string{"model"}, []string{"provider"}, map[string]string{"label": value}); err != nil {
						t.Error(err)
						return
					}
				} else {
					got := ks.Snapshot(ks.Authenticate(raw))
					if got == nil {
						t.Error("authentication failed")
						return
					}
					if got.Name == "" || got.Owner == "" || got.Metadata["label"] == "" || !got.CanAccessModel("model") || !got.CanAccessProvider("provider") || got.UpdatedAt.IsZero() {
						t.Error("missing key fields")
						return
					}
				}
			}
		}(worker%2 == 0)
	}
	close(start)
	wg.Wait()
}

func TestSnapshotRacePreservesCanonicalCredits(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{
		Key: "managed-key", Name: "initial", Owner: "initial", KeyType: "managed", CreditBalance: 1,
		Models: []string{"initial"}, Providers: []string{"initial"}, Metadata: map[string]string{"label": "initial"},
	}}})
	key := ks.Authenticate("managed-key")
	before := ks.Snapshot(key)
	beforeUpdatedAt := key.UpdatedAt
	start := make(chan struct{})
	var wg sync.WaitGroup
	const workers, iterations = 4, 500
	for worker := 0; worker < workers; worker++ {
		wg.Add(2)
		go func() {
			defer wg.Done()
			<-start
			for i := 0; i < iterations; i++ {
				value := fmt.Sprint(i)
				if _, err := ks.Update(key.ID, &value, &value, []string{value}, []string{value}, map[string]string{"label": value}); err != nil {
					t.Error(err)
					return
				}
				view := ks.Snapshot(key)
				if view.Name != view.Owner || view.Name != view.Metadata["label"] || view.Name != view.AllowedModels[0] || view.Name != view.AllowedProviders[0] {
					t.Error("snapshot mixed updates")
				}
			}
		}()
		go func() {
			defer wg.Done()
			<-start
			for i := 0; i < iterations; i++ {
				// Retained Authenticate pointers and fresh Get pointers must both
				// charge the canonical balance, even while Update runs.
				key.DeductMicros(1)
				ks.Get(key.ID).DeductMicros(1)
			}
		}()
	}
	close(start)
	wg.Wait()
	if got, want := ks.Get(key.ID).BalanceMicros(), int64(1_000_000-2*workers*iterations); got != want {
		t.Fatalf("balance = %d, want %d", got, want)
	}
	if ks.Lookup("managed-key") != key || ks.Get(key.ID) != key {
		t.Fatal("Update replaced the canonical key")
	}
	if before.Name != "initial" || before.Owner != "initial" || before.Metadata["label"] != "initial" || before.AllowedModels[0] != "initial" || before.AllowedProviders[0] != "initial" || before.UpdatedAt != beforeUpdatedAt {
		t.Fatal("Update changed a retained snapshot")
	}
	if before.GetLastUsedAt() == nil || before.BalanceMicros() != 1_000_000 {
		t.Fatal("snapshot omitted atomic values")
	}
	if ks.Snapshot(nil) != nil {
		t.Fatal("nil key must have a nil snapshot")
	}
}
