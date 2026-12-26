package auth

import (
	"context"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The limits of a key come with it on every way into the store.
func TestTheLimitsOfAKeyComeWithIt(t *testing.T) {
	marked := map[string]string{"org_id": "o", "user_id": "u", "rate_limit_rpm": "7", "rate_limit_tpm": "900", "rate_limits_enforced": "rate_limit_rpm,rate_limit_tpm"}
	ks := NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{{Name: "file", Key: "sk-file", RateLimitRPM: 3, Metadata: marked}}})
	want := func(how string, k *APIKey, rpm, tpm int, tighten bool) {
		t.Helper()
		if k == nil || k.RateLimitRPM != rpm || k.RateLimitTPM != tpm || k.LimitsOnlyTighten() != tighten {
			t.Errorf("%s: %+v, want %d and %d, tighten only %v", how, k, rpm, tpm, tighten)
		}
	}
	made, _ := ks.Create("app", "", nil, nil, marked)
	want("made", made, 7, 900, true)
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "k-listed", Name: "listed", KeyHash: strings.Repeat("a", 64), Metadata: marked}}); n != 1 {
		t.Fatalf("%d keys were taken from the list, want one", n)
	}
	want("listed", ks.Get("k-listed"), 7, 900, true)
	keys := ks.List() // in no order
	file := keys[slices.IndexFunc(keys, func(k *APIKey) bool { return k.Name == "file" })]
	want("of the config file", file, 3, 0, false)
	if _, err := ks.Update("k-listed", nil, nil, nil, nil, map[string]string{"rate_limit_rpm": "2"}); err != nil {
		t.Fatal(err)
	}
	want("changed", ks.Get("k-listed"), 2, 900, true)
	if _, err := ks.Update(file.ID, nil, nil, nil, nil, map[string]string{"env": "test"}); err != nil {
		t.Fatal(err)
	}
	want("of the config file, after an edit", ks.Get(file.ID), 3, 0, false)

	// The copy that another gateway left names them in the metadata alone.
	hash := HashKey("sk-shared")
	ks.SetSharedKeyLookup(func(context.Context, string) (*APIKey, error) {
		return &APIKey{ID: "k-shared", KeyHash: hash, Status: "active", Source: "sync", Metadata: marked}, nil
	})
	want("of another gateway", ks.Lookup("sk-shared"), 7, 900, true)

	if rpm, tpm, tighten := ks.OwnLimits("k-shared"); rpm != 7 || tpm != 900 || !tighten {
		t.Errorf("OwnLimits: %d, %d, %v", rpm, tpm, tighten)
	}
	if rpm, tpm, tighten := ks.OwnLimits(file.ID); rpm != 3 || tpm != 0 || tighten {
		t.Errorf("OwnLimits of the config file's key: %d, %d, %v", rpm, tpm, tighten)
	}
	if rpm, tpm, tighten := ks.OwnLimits("nobody"); rpm != 0 || tpm != 0 || tighten {
		t.Errorf("OwnLimits of no key: %d, %d, %v", rpm, tpm, tighten)
	}
}
