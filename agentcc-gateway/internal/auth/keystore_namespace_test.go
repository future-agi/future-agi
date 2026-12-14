package auth

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// captureLogs sends the default logger to a buffer for the rest of the test.
func captureLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &logs
}

// applyPulled applies keys as a key sync pull does: the pull starts, then its
// response is applied.
func applyPulled(ks *KeyStore, keys []SyncedKey) int {
	loaded, _ := ks.ApplyPulledKeys(ks.BeginKeySyncPull(), keys)
	return loaded
}

var syncPaths = map[string]func(*KeyStore, []SyncedKey) int{
	"SyncFromHashes":  (*KeyStore).SyncFromHashes,
	"LoadFromHashes":  (*KeyStore).LoadFromHashes,
	"ApplyPulledKeys": applyPulled,
	"loadWalk": func(ks *KeyStore, keys []SyncedKey) int {
		return ks.loadWalk(keys, ks.beginWalk(), false)
	},
}

// Config-file keys are counted in their own cfg_ namespace, never key_.
func TestNewKeyStore_ConfigKeysUseCfgIDs(t *testing.T) {
	ks := NewKeyStore(authCfg(
		config.AuthKeyConfig{Name: "a", Key: "sk-agentcc-a"},
		config.AuthKeyConfig{Name: "skipped", Key: ""},
		config.AuthKeyConfig{Name: "b", Key: "sk-agentcc-b", KeyType: "managed", CreditBalance: 1},
	))

	for id, name := range map[string]string{"cfg_1": "a", "cfg_2": "b"} {
		if k := ks.Get(id); k == nil || k.Name != name || k.Source != "config" {
			t.Errorf("%s = %+v, want config key %s", id, k, name)
		}
	}
	for _, id := range []string{"key_1", "key_2"} {
		if k := ks.Get(id); k != nil {
			t.Errorf("config key registered under %s", id)
		}
	}
}

// The incident: a gateway with one config key (the internal service key) could
// never load a control-plane key stored as key_1, because the config key held
// that id. Now both load, and every synced key is counted.
func TestSync_LegacyCountedIDLoadsBesideConfigKey(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "internal-service", Key: "sk-agentcc-internal", KeyType: "internal"})
	synced := []SyncedKey{
		{ID: "key_1", Name: "legacy-counted", KeyHash: HashKey("sk-agentcc-legacy-1")},
		{ID: "key_2", Name: "legacy-counted-2", KeyHash: HashKey("sk-agentcc-legacy-2")},
		{ID: "key_0123456789abcdef01234567", Name: "random", KeyHash: HashKey("sk-agentcc-random")},
	}

	for name, load := range syncPaths {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(cfg)
			if loaded := load(ks, synced); loaded != len(synced) {
				t.Errorf("loaded %d/%d synced keys", loaded, len(synced))
			}
			if k := ks.Authenticate("sk-agentcc-legacy-1"); k == nil || k.ID != "key_1" || k.Source != "sync" {
				t.Errorf("synced key_1 = %+v, want it loaded under key_1", k)
			}
			if k := ks.Authenticate("sk-agentcc-internal"); k == nil || k.ID != "cfg_1" || k.Source != "config" {
				t.Errorf("config key = %+v, want it untouched under cfg_1", k)
			}
			if ks.Count() != 1+len(synced) {
				t.Errorf("Count() = %d, want %d", ks.Count(), 1+len(synced))
			}
		})
	}
}

// While a credit balance is still stored under a managed config key's legacy
// key_N id, a synced key with that id is refused: it would spend the balance.
// Nothing is moved or deleted. Once the balance is gone, the key loads.
func TestSync_RefusesLegacyIDWhileConfigBalanceHeld(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "managed-config", Key: "sk-agentcc-managed-config", KeyType: "managed", CreditBalance: 5})
	synced := []SyncedKey{
		{ID: "key_1", Name: "customer-key-name", KeyHash: HashKey("sk-agentcc-legacy")},
		{ID: "key_1", Name: "customer-key-name", KeyHash: HashKey("sk-agentcc-legacy")},
		{ID: "key_9", Name: "fine", KeyHash: HashKey("sk-agentcc-fine")},
	}

	for name, load := range syncPaths {
		t.Run(name, func(t *testing.T) {
			logs := captureLogs(t)
			ks := NewKeyStore(cfg)
			held := true
			var asked []string
			ks.SetLegacyConfigBalanceCheck(func(id string) bool {
				asked = append(asked, id)
				return held
			})

			if loaded := load(ks, synced); loaded != 1 {
				t.Errorf("loaded = %d while the legacy balance is held, want 1", loaded)
			}
			if ks.Authenticate("sk-agentcc-legacy") != nil || ks.Get("key_1") != nil {
				t.Error("a key with the legacy id loaded while its balance is held")
			}
			if k := ks.Authenticate("sk-agentcc-fine"); k == nil || k.ID != "key_9" {
				t.Error("an unrelated synced key was refused")
			}
			if len(asked) != 1 || asked[0] != "key_1" {
				t.Errorf("balance check asked for %v, want only key_1 once", asked)
			}
			out := logs.String()
			if n := strings.Count(out, "code=legacy_config_balance"); n != 1 {
				t.Errorf("%d refusal log lines, want 1 per sync:\n%s", n, out)
			}
			if !strings.Contains(out, "id=key_1") {
				t.Errorf("refusal log does not name the id:\n%s", out)
			}
			if strings.Contains(out, "customer-key-name") || strings.Contains(out, HashKey("sk-agentcc-legacy")) {
				t.Errorf("refusal log carries the key's name or hash:\n%s", out)
			}
			if k := ks.Get("cfg_1"); k == nil || k.BalanceMicros() != USDToMicros(5) {
				t.Errorf("config key = %+v, want it untouched under cfg_1", k)
			}

			held = false
			load(ks, synced)
			if k := ks.Authenticate("sk-agentcc-legacy"); k == nil || k.ID != "key_1" {
				t.Errorf("key_1 = %+v once the legacy balance is gone, want it loaded", k)
			}
		})
	}
}

// A paged walk loads its set as SyncFromHashes does: the config key keeps its
// cfg_ id, and a synced key with the legacy id is refused while the balance
// is still stored under it, whichever page carries that key.
func TestSync_PagedWalkRefusesLegacyIDWhileConfigBalanceHeld(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "managed-config", Key: "sk-agentcc-managed-config", KeyType: "managed", CreditBalance: 5})
	ks := NewKeyStore(cfg)
	ks.SetLegacyConfigBalanceCheck(func(string) bool { return true })
	controlPlane, requests := pagedControlPlane(t,
		[]map[string]any{keyEntry("key_9", "sk-agentcc-fine")},
		[]map[string]any{keyEntry("key_1", "sk-agentcc-legacy")},
	)

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
	if n := len(requests()); n != 2 {
		t.Fatalf("pages read = %d, want 2", n)
	}

	if k := ks.Lookup("sk-agentcc-legacy"); k != nil {
		t.Fatalf("a walk loaded the key with the legacy id as %+v while its balance is held", k)
	}
	if k := ks.Authenticate("sk-agentcc-fine"); k == nil || k.ID != "key_9" {
		t.Errorf("key_9 = %+v, want the unrelated key loaded", k)
	}
	if k := ks.Get("cfg_1"); k == nil || k.Source != "config" || k.BalanceMicros() != USDToMicros(5) {
		t.Errorf("config key = %+v, want it untouched under cfg_1", k)
	}
}

// Only a managed config key can have left a balance behind, so for any other
// config key the balance check is never consulted.
func TestSync_LegacyBalanceCheckOnlyForManagedConfigKeys(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "internal-service", Key: "sk-agentcc-internal", KeyType: "internal"}))
	asked := 0
	ks.SetLegacyConfigBalanceCheck(func(string) bool {
		asked++
		return true
	})

	if loaded := ks.SyncFromHashes([]SyncedKey{{ID: "key_1", KeyHash: HashKey("sk-agentcc-legacy")}}); loaded != 1 {
		t.Errorf("loaded = %d, want 1", loaded)
	}
	if asked != 0 {
		t.Errorf("balance check asked %d times for a store with no managed config key", asked)
	}
}

// idTaken still refuses a synced key whose id truly belongs to another key.
func TestSync_IDTakenStillRefusesTrueDuplicates(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config-key"})

	for name, load := range syncPaths {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(cfg)
			loaded := load(ks, []SyncedKey{
				{ID: "key_1", Name: "first", KeyHash: HashKey("sk-agentcc-first")},
				{ID: "key_1", Name: "second", KeyHash: HashKey("sk-agentcc-second")},
				{ID: "cfg_1", Name: "posing-as-config", KeyHash: HashKey("sk-agentcc-posing")},
			})
			if loaded != 1 {
				t.Errorf("loaded = %d, want 1", loaded)
			}
			if k := ks.Get("key_1"); k == nil || k.Name != "first" {
				t.Errorf("key_1 = %+v, want the first key", k)
			}
			if ks.Authenticate("sk-agentcc-second") != nil || ks.Authenticate("sk-agentcc-posing") != nil {
				t.Error("a key whose id belongs to another key was loaded")
			}
			if k := ks.Get("cfg_1"); k == nil || k.Name != "config-key" {
				t.Errorf("cfg_1 = %+v, want the config key untouched", k)
			}
		})
	}
}
