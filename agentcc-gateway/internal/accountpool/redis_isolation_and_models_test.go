package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func testRedisClient(t *testing.T) redis.UniversalClient {
	t.Helper()
	addr := strings.TrimSpace(os.Getenv("TEST_REDIS_ADDR"))
	if addr == "" {
		addr = "127.0.0.1:6379"
	}
	rdb := redis.NewClient(&redis.Options{Addr: addr})
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		_ = rdb.Close()
		t.Skipf("redis unavailable at %s: %v", addr, err)
	}
	t.Cleanup(func() { _ = rdb.Close() })
	return rdb
}

// OME-1901: RedisStore persists accounts per workspace (<prefix>accounts:ws:<ws>)
// so List(ws) never HGETALLs other tenants' accounts, Count is O(1), and pre-existing
// legacy global-hash entries migrate transparently.
func TestOME1901_RedisStorePerWorkspaceIsolationAndLegacyMigration(t *testing.T) {
	rdb := testRedisClient(t)
	prefix := fmt.Sprintf("test:ome1901:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		keys, _ := rdb.Keys(ctx, prefix+"*").Result()
		if len(keys) > 0 {
			_ = rdb.Del(ctx, keys...).Err()
		}
	})

	store, err := NewRedisStore(rdb, prefix)
	if err != nil {
		t.Fatalf("NewRedisStore: %v", err)
	}

	now := time.Now().UTC().Truncate(time.Second)
	a1 := &Account{ID: "pool_a1", WorkspaceID: "ws-alpha", Provider: "openai", Label: "A1", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, Models: []string{"gpt-4o"}, CreatedAt: now, UpdatedAt: now}
	b1 := &Account{ID: "pool_b1", WorkspaceID: "ws-beta", Provider: "openai", Label: "B1", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, Models: []string{"gpt-4o"}, CreatedAt: now.Add(time.Second), UpdatedAt: now.Add(time.Second)}

	if err := store.Put(a1); err != nil {
		t.Fatalf("Put a1: %v", err)
	}
	if err := store.Put(b1); err != nil {
		t.Fatalf("Put b1: %v", err)
	}

	// Verify accounts live in separate per-workspace hashes, NOT the legacy global hash.
	ctx := context.Background()
	if n, _ := rdb.HLen(ctx, prefix+"accounts").Result(); n != 0 {
		t.Fatalf("legacy global hash has %d entries, want 0", n)
	}
	if n, _ := rdb.HLen(ctx, prefix+"accounts:ws:ws-alpha").Result(); n != 1 {
		t.Fatalf("ws-alpha hash len = %d, want 1", n)
	}
	if n, _ := rdb.HLen(ctx, prefix+"accounts:ws:ws-beta").Result(); n != 1 {
		t.Fatalf("ws-beta hash len = %d, want 1", n)
	}

	if got := store.Count("ws-alpha"); got != 1 {
		t.Fatalf("Count(ws-alpha) = %d, want 1", got)
	}
	if got := store.Count("ws-empty"); got != 0 {
		t.Fatalf("Count(ws-empty) = %d, want 0", got)
	}
	if got := store.Count(""); got != 2 {
		t.Fatalf("Count(\"\") = %d, want 2", got)
	}
	if got := store.CountUnverified(""); got != 2 {
		t.Fatalf("CountUnverified(\"\") = %d, want 2", got)
	}

	alphaList := store.List("ws-alpha")
	if len(alphaList) != 1 || alphaList[0].ID != "pool_a1" {
		t.Fatalf("List(ws-alpha) = %+v, want only pool_a1", alphaList)
	}
	if emptyList := store.List("ws-empty"); len(emptyList) != 0 {
		t.Fatalf("List(ws-empty) = %+v, want empty", emptyList)
	}

	// Update marks pool_a1 verified and drops it from the global unverified set.
	updated, err := store.Update("pool_a1", func(a *Account) error {
		a.ModelsVerified = true
		return nil
	})
	if err != nil || !updated.ModelsVerified {
		t.Fatalf("Update(pool_a1) = %+v, %v", updated, err)
	}
	if got := store.CountUnverified(""); got != 1 {
		t.Fatalf("CountUnverified after verify = %d, want 1", got)
	}

	// Seed a legacy global-hash entry on a fresh RedisStore and verify lazy migration.
	legacyAcct := &Account{ID: "pool_legacy", WorkspaceID: "ws-legacy", Provider: "anthropic", Label: "Legacy", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, Models: []string{"claude-sonnet-4-5"}, CreatedAt: now, UpdatedAt: now}
	rawLegacy, _ := json.Marshal(legacyAcct)
	if err := rdb.HSet(ctx, prefix+"accounts", legacyAcct.ID, rawLegacy).Err(); err != nil {
		t.Fatalf("seed legacy: %v", err)
	}
	store2, _ := NewRedisStore(rdb, prefix)
	gotLegacy := store2.List("ws-legacy")
	if len(gotLegacy) != 1 || gotLegacy[0].ID != "pool_legacy" {
		t.Fatalf("migrated List(ws-legacy) = %+v, want pool_legacy", gotLegacy)
	}
	if n, _ := rdb.HLen(ctx, prefix+"accounts").Result(); n != 0 {
		t.Fatalf("legacy global hash still has %d entries after migration", n)
	}

	if deleted, err := store2.DeleteDurable("pool_legacy"); err != nil || !deleted {
		t.Fatalf("DeleteDurable(pool_legacy) = %v, %v", deleted, err)
	}
	if _, ok := store2.Get("pool_legacy"); ok {
		t.Fatalf("deleted account still present")
	}
}

// OME-1901: Unverified tokens cannot exhaust the global connected account cap.
func TestOME1901_UnverifiedAccountCapProtectsGlobalPool(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewFileStore("")
	if err != nil {
		t.Fatal(err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Stop()
	mgr.SetAccountLimits(100, 10000)
	mgr.SetUnverifiedAccountLimits(2, 3)

	ws1Admin := Caller{WorkspaceID: "ws-1", UserID: "u-1", IsAdmin: true}
	ws2Admin := Caller{WorkspaceID: "ws-2", UserID: "u-2", IsAdmin: true}

	for i := 0; i < 2; i++ {
		if _, err := mgr.CreateAccount(ws1Admin, CreateAccountRequest{
			Provider: "openai", Label: fmt.Sprintf("u%d", i), AuthType: AuthTypeOAuth2,
			Scope: ScopeWorkspacePool, OAuthAccessToken: fmt.Sprintf("tok-ws1-%d", i),
		}); err != nil {
			t.Fatalf("ws1 create %d: %v", i, err)
		}
	}
	// 3rd unverified account in ws-1 is blocked by workspace unverified cap.
	if _, err := mgr.CreateAccount(ws1Admin, CreateAccountRequest{
		Provider: "openai", Label: "u2", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-ws1-2",
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("ws1 3rd unverified create err = %v, want ErrQuotaExceeded", err)
	}

	// ws-2 can create 1 unverified account (global unverified reaches 3), then 2nd is blocked.
	if _, err := mgr.CreateAccount(ws2Admin, CreateAccountRequest{
		Provider: "openai", Label: "b0", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-ws2-0",
	}); err != nil {
		t.Fatalf("ws2 create 0: %v", err)
	}
	if _, err := mgr.CreateAccount(ws2Admin, CreateAccountRequest{
		Provider: "openai", Label: "b1", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-ws2-1",
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("ws2 global unverified cap err = %v, want ErrQuotaExceeded", err)
	}
}

// OME-1515: models_verified is always serialized in JSON (even when false),
// and user_models / discovered_models stay cleanly separated across live refreshes.
func TestOME1515_ModelsVerifiedExplicitFalseAndUserDiscoveredSeparation(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewFileStore("")
	if err != nil {
		t.Fatal(err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Stop()

	admin := Caller{WorkspaceID: "ws-m1515", UserID: "u-admin", IsAdmin: true}
	view, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "anthropic",
		Label:            "Explicit models account",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oauth-token-1515",
		Models:           []string{"custom-pinned-model"},
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	raw, err := json.Marshal(view)
	if err != nil {
		t.Fatalf("Marshal AccountView: %v", err)
	}
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		t.Fatalf("Unmarshal AccountView: %v", err)
	}
	mv, present := payload["models_verified"]
	if !present || mv != false {
		t.Fatalf("models_verified in JSON = (%v, present=%v), want explicit false: %s", mv, present, string(raw))
	}
	if len(view.UserModels) != 1 || view.UserModels[0] != "custom-pinned-model" {
		t.Fatalf("UserModels = %v, want [custom-pinned-model]", view.UserModels)
	}
	if len(view.DiscoveredModels) != 0 {
		t.Fatalf("DiscoveredModels = %v, want empty before refresh", view.DiscoveredModels)
	}

	// Simulate live /models discovery returning a different set of models.
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"gpt-6.2-sol"},{"id":"gpt-4.1"}]}`))
	}))
	defer up.Close()
	mgr.mu.Lock()
	mgr.refreshClient = up.Client()
	mgr.providerBaseOverrides = map[string]string{"anthropic": up.URL}
	mgr.mu.Unlock()

	if _, err := mgr.RefreshModels(context.Background(), admin); err != nil {
		t.Fatalf("RefreshModels: %v", err)
	}

	views, err := mgr.ListAccounts(admin)
	if err != nil || len(views) != 1 {
		t.Fatalf("ListAccounts = %+v, %v", views, err)
	}
	got := views[0]
	if !got.ModelsVerified {
		t.Fatalf("ModelsVerified after live refresh = false, want true")
	}
	if len(got.UserModels) != 1 || got.UserModels[0] != "custom-pinned-model" {
		t.Fatalf("UserModels after refresh = %v, want [custom-pinned-model]", got.UserModels)
	}
	if len(got.DiscoveredModels) != 2 {
		t.Fatalf("DiscoveredModels after refresh = %v, want 2 live models", got.DiscoveredModels)
	}
	if len(got.Models) != 3 {
		t.Fatalf("merged Models = %v, want user_models + discovered_models (3)", got.Models)
	}
}
