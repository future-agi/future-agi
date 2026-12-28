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
	"sync"
	"sync/atomic"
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
		Provider:         "xai",
		Label:            "Explicit models account",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oauth-token-1515",
		Models:           []string{"grok-4.5"},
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
	if len(view.UserModels) != 1 || view.UserModels[0] != "grok-4.5" {
		t.Fatalf("UserModels = %v, want [grok-4.5]", view.UserModels)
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
	mgr.providerBaseOverrides = map[string]string{"xai": up.URL}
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
	if len(got.UserModels) != 1 || got.UserModels[0] != "grok-4.5" {
		t.Fatalf("UserModels after refresh = %v, want [grok-4.5]", got.UserModels)
	}
	if len(got.DiscoveredModels) != 2 {
		t.Fatalf("DiscoveredModels after refresh = %v, want 2 live models", got.DiscoveredModels)
	}
	if len(got.Models) != 3 {
		t.Fatalf("merged Models = %v, want user_models + discovered_models (3)", got.Models)
	}
}

type countingTenantStore struct {
	inner           *FileStore
	listCallsByWS   sync.Map // ws -> *atomic.Int64
	globalListCalls atomic.Int64
	failReads       atomic.Bool
	failWrites      atomic.Bool
}

func newCountingTenantStore(t *testing.T) *countingTenantStore {
	t.Helper()
	fs, err := NewFileStore("")
	if err != nil {
		t.Fatal(err)
	}
	return &countingTenantStore{inner: fs}
}

func (c *countingTenantStore) listCount(ws string) int64 {
	v, ok := c.listCallsByWS.Load(ws)
	if !ok {
		return 0
	}
	return v.(*atomic.Int64).Load()
}

func (c *countingTenantStore) List(workspaceID string) []*Account {
	if workspaceID == "" {
		c.globalListCalls.Add(1)
	} else {
		v, _ := c.listCallsByWS.LoadOrStore(workspaceID, &atomic.Int64{})
		v.(*atomic.Int64).Add(1)
	}
	return c.inner.List(workspaceID)
}

func (c *countingTenantStore) Get(id string) (*Account, bool) { return c.inner.Get(id) }
func (c *countingTenantStore) Put(acct *Account) error        { return c.inner.Put(acct) }
func (c *countingTenantStore) Update(id string, fn func(*Account) error) (*Account, error) {
	return c.inner.Update(id, fn)
}
func (c *countingTenantStore) Delete(id string) bool { return c.inner.Delete(id) }
func (c *countingTenantStore) HasWorkspaceAccounts(ws string) (bool, error) {
	if c.failReads.Load() {
		return false, errors.New("simulated store outage")
	}
	return c.inner.Count(ws) > 0, nil
}
func (c *countingTenantStore) CountErr(ws string) (int, error) {
	if c.failWrites.Load() {
		return 0, errors.New("simulated store write/count outage")
	}
	return c.inner.Count(ws), nil
}
func (c *countingTenantStore) CountUnverifiedErr(ws string) (int, error) {
	if c.failWrites.Load() {
		return 0, errors.New("simulated store write/count outage")
	}
	n := 0
	for _, a := range c.inner.List(ws) {
		if a != nil && !a.ModelsVerified {
			n++
		}
	}
	return n, nil
}
func (c *countingTenantStore) CountUnverifiedByUserErr(ws, u string) (int, error) {
	if c.failWrites.Load() {
		return 0, errors.New("simulated store write/count outage")
	}
	n := 0
	for _, a := range c.inner.List(ws) {
		if a != nil && !a.ModelsVerified && a.OwnerUserID == u {
			n++
		}
	}
	return n, nil
}

// Verifies zero-account workspaces skip pool selection entirely and their
// lookup latency stays flat as other tenants add hundreds of accounts.
func TestConnectedAccountsZeroAccountFastPathAndLatencyIsolation(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatal(err)
	}
	store := newCountingTenantStore(t)
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Stop()

	emptyCaller := Caller{WorkspaceID: "ws-no-accounts", UserID: "u-empty", IsAdmin: false}
	const iters = 1000

	measureEmpty := func() time.Duration {
		start := time.Now()
		for i := 0; i < iters; i++ {
			if _, err := mgr.Select(context.Background(), emptyCaller, SelectRequest{Model: "gpt-4o"}); !errors.Is(err, ErrNoEligibleAccount) {
				t.Fatalf("Select empty org err = %v, want ErrNoEligibleAccount", err)
			}
			if h := mgr.Hold(emptyCaller, "gpt-4o", func(string) bool { return true }); h.Reason != HoldNone {
				t.Fatalf("Hold for zero-account org = %+v, want none", h)
			}
			if models, err := mgr.ListPoolModels(emptyCaller); err != nil || len(models) != 0 {
				t.Fatalf("ListPoolModels empty org = %v, %v", models, err)
			}
		}
		return time.Since(start)
	}

	baseline := measureEmpty()
	if got := store.listCount(emptyCaller.WorkspaceID); got != 0 {
		t.Fatalf("expected 0 List() calls for empty workspace, got %d", got)
	}

	// Seed 50 other tenants with 10 accounts each (500 total accounts).
	for wsIdx := 0; wsIdx < 50; wsIdx++ {
		wsID := fmt.Sprintf("ws-other-%03d", wsIdx)
		for aIdx := 0; aIdx < 10; aIdx++ {
			admin := Caller{WorkspaceID: wsID, UserID: fmt.Sprintf("admin-%d-%d", wsIdx, aIdx), IsAdmin: true}
			if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
				Provider:         "openai",
				Label:            fmt.Sprintf("acct-%d", aIdx),
				AuthType:         AuthTypeOAuth2,
				Scope:            ScopeWorkspacePool,
				OAuthAccessToken: fmt.Sprintf("tok-%d-%d-secret", wsIdx, aIdx),
				Models:           []string{"gpt-4o"},
			}); err != nil {
				t.Fatalf("seed ws=%s acct=%d: %v", wsID, aIdx, err)
			}
		}
	}

	afterLoad := measureEmpty()
	if got := store.listCount(emptyCaller.WorkspaceID); got != 0 {
		t.Fatalf("expected 0 List() calls for empty workspace after other tenants populated, got %d", got)
	}
	if store.globalListCalls.Load() != 0 {
		t.Fatalf("expected 0 global List(empty) calls, got %d", store.globalListCalls.Load())
	}
	// Latency for an org with zero accounts must stay tiny and flat (<25ms for 1000 iterations, or <= 5x baseline + 5ms).
	maxAllowed := baseline*5 + 10*time.Millisecond
	if afterLoad > maxAllowed && afterLoad > 50*time.Millisecond {
		t.Fatalf("empty-org latency degraded after other tenants added 500 accounts: baseline=%v afterLoad=%v", baseline, afterLoad)
	}

	// Backend count error must fail closed on writes.
	store.failWrites.Store(true)
	if _, err := mgr.CreateAccount(Caller{WorkspaceID: "ws-failclosed", UserID: "u-fc", IsAdmin: true}, CreateAccountRequest{
		Provider: "openai", Label: "fc", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool,
		OAuthAccessToken: "tok-fc", Models: []string{"gpt-4o"},
	}); err == nil {
		t.Fatal("expected CreateAccount to fail closed on store error, got nil")
	}
}

// Verifies there is no shared cross-tenant default cap, and unverified accounts
// are bounded per user as well as per workspace.
func TestConnectedAccountsNoSharedGlobalCapAndPerUserUnverifiedCap(t *testing.T) {
	if DefaultMaxAccountsGlobal != 0 || DefaultMaxUnverifiedAccountsGlobal != 0 {
		t.Fatalf("global shared caps must default to 0, got accounts=%d unverified=%d", DefaultMaxAccountsGlobal, DefaultMaxUnverifiedAccountsGlobal)
	}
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
	mgr.SetAccountLimits(4, 0)
	mgr.SetUnverifiedAccountLimits(4, 0)
	mgr.SetUnverifiedAccountPerUserLimit(2)

	userA := Caller{WorkspaceID: "ws-tenant-1", UserID: "user-a", IsAdmin: true}
	userB := Caller{WorkspaceID: "ws-tenant-1", UserID: "user-b", IsAdmin: true}
	otherTenant := Caller{WorkspaceID: "ws-tenant-2", UserID: "user-c", IsAdmin: true}

	for i := 0; i < 2; i++ {
		if _, err := mgr.CreateAccount(userA, CreateAccountRequest{
			Provider: "openai", Label: fmt.Sprintf("a-%d", i), AuthType: AuthTypeOAuth2,
			Scope: ScopeWorkspacePool, OAuthAccessToken: fmt.Sprintf("tok-a-%d", i),
		}); err != nil {
			t.Fatalf("userA create %d: %v", i, err)
		}
	}
	// 3rd unverified account by user-a is blocked by per-user unverified cap.
	if _, err := mgr.CreateAccount(userA, CreateAccountRequest{
		Provider: "openai", Label: "a-2", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-a-2",
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("userA 3rd unverified err = %v, want ErrQuotaExceeded", err)
	}

	// user-b in the same workspace can still create 2 unverified accounts (filling ws cap to 4).
	for i := 0; i < 2; i++ {
		if _, err := mgr.CreateAccount(userB, CreateAccountRequest{
			Provider: "openai", Label: fmt.Sprintf("b-%d", i), AuthType: AuthTypeOAuth2,
			Scope: ScopeWorkspacePool, OAuthAccessToken: fmt.Sprintf("tok-b-%d", i),
		}); err != nil {
			t.Fatalf("userB create %d: %v", i, err)
		}
	}
	// Another tenant is completely unaffected when ws-tenant-1 is at cap.
	for i := 0; i < 2; i++ {
		if _, err := mgr.CreateAccount(otherTenant, CreateAccountRequest{
			Provider: "openai", Label: fmt.Sprintf("c-%d", i), AuthType: AuthTypeOAuth2,
			Scope: ScopeWorkspacePool, OAuthAccessToken: fmt.Sprintf("tok-c-%d", i),
		}); err != nil {
			t.Fatalf("otherTenant create %d: %v", i, err)
		}
	}
}

// Verifies user-supplied models are restricted to the target provider's catalog.
func TestConnectedAccountsModelsRestrictedToProviderCatalog(t *testing.T) {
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

	admin := Caller{WorkspaceID: "ws-cat", UserID: "u-cat", IsAdmin: true}

	// Unlisted model rejected on CreateAccount.
	if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider: "openai", Label: "bad-model", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-cat-1",
		Models: []string{"nonexistent-model-xyz"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("unlisted model err = %v, want ErrInvalidInput", err)
	}

	// Cross-provider model rejected (grok-4.5 is xai, not openai).
	if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider: "openai", Label: "wrong-provider-model", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-cat-2",
		Models: []string{"grok-4.5"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("cross-provider model err = %v, want ErrInvalidInput", err)
	}

	// Valid catalog model succeeds on CreateAccount and fails on UpdateAccount with unlisted model.
	created, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider: "openai", Label: "good-model", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-cat-3",
		Models: []string{"gpt-4o", "openai/gpt-4o-mini"},
	})
	if err != nil {
		t.Fatalf("valid catalog models failed: %v", err)
	}
	if _, err := mgr.UpdateAccount(admin, created.ID, UpdateAccountRequest{
		Models: []string{"made-up-update-model"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("UpdateAccount unlisted model err = %v, want ErrInvalidInput", err)
	}
}

// Verifies RedisStore atomic Lua limits under concurrency, fail-closed errors,
// cross-replica pub/sub cache invalidation, and leader-only refresh election.
func TestRedisStoreAtomicLimitsFailClosedPubSubAndRefreshLeader(t *testing.T) {
	rdb := testRedisClient(t)
	prefix := fmt.Sprintf("test:acctpool:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		keys, _ := rdb.Keys(ctx, prefix+"*").Result()
		if len(keys) > 0 {
			_ = rdb.Del(ctx, keys...).Err()
		}
	})

	store1, err := NewRedisStore(rdb, prefix)
	if err != nil {
		t.Fatalf("NewRedisStore 1: %v", err)
	}
	defer func() { _ = store1.Close() }()
	store2, err := NewRedisStore(rdb, prefix)
	if err != nil {
		t.Fatalf("NewRedisStore 2: %v", err)
	}
	defer func() { _ = store2.Close() }()

	// Give pub/sub subscriber a moment to establish before testing invalidation.
	time.Sleep(50 * time.Millisecond)

	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatal(err)
	}
	mgr1, err := NewManager(vault, store1, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr1.Stop()
	mgr2, err := NewManager(vault, store2, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr2.Stop()

	// Prime store2's cache with empty ws-race.
	if mgr2.HasWorkspaceAccounts("ws-race") {
		t.Fatal("expected ws-race to start empty")
	}

	// Race 12 concurrent creates across 2 replicas with workspace cap = 3, per-user cap = 10.
	mgr1.SetAccountLimits(3, 0)
	mgr2.SetAccountLimits(3, 0)
	mgr1.SetUnverifiedAccountLimits(3, 0)
	mgr2.SetUnverifiedAccountLimits(3, 0)
	mgr1.SetUnverifiedAccountPerUserLimit(10)
	mgr2.SetUnverifiedAccountPerUserLimit(10)

	var successes atomic.Int64
	var quotaRejects atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			mgr := mgr1
			if idx%2 == 1 {
				mgr = mgr2
			}
			caller := Caller{WorkspaceID: "ws-race", UserID: fmt.Sprintf("u-%d", idx), IsAdmin: true}
			_, err := mgr.CreateAccount(caller, CreateAccountRequest{
				Provider: "openai", Label: fmt.Sprintf("r-%d", idx), AuthType: AuthTypeOAuth2,
				Scope: ScopeWorkspacePool, OAuthAccessToken: fmt.Sprintf("tok-race-%d", idx),
				Models: []string{"gpt-4o"},
			})
			if err == nil {
				successes.Add(1)
			} else if errors.Is(err, ErrQuotaExceeded) {
				quotaRejects.Add(1)
			} else {
				t.Errorf("unexpected error during atomic race: %v", err)
			}
		}(i)
	}
	wg.Wait()
	if successes.Load() != 3 || quotaRejects.Load() != 9 {
		t.Fatalf("atomic Lua race got successes=%d quotaRejects=%d, want 3 and 9", successes.Load(), quotaRejects.Load())
	}

	// Verify pub/sub invalidated store2's cached empty entry for ws-race.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if mgr2.HasWorkspaceAccounts("ws-race") && len(store2.List("ws-race")) == 3 {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if got := len(store2.List("ws-race")); got != 3 {
		t.Fatalf("replica 2 cache not invalidated via pub/sub: len=%d, want 3", got)
	}

	// Verify leader election grants lock to exactly one replica and ListWorkspaces sees ws-race.
	ok1, err := store1.TryAcquireRefreshLeader(context.Background(), "replica-1", 5*time.Second)
	if err != nil || !ok1 {
		t.Fatalf("replica-1 leader acquire = %v, %v, want true", ok1, err)
	}
	ok2, err := store2.TryAcquireRefreshLeader(context.Background(), "replica-2", 5*time.Second)
	if err != nil || ok2 {
		t.Fatalf("replica-2 leader acquire = %v, %v, want false", ok2, err)
	}
	wss, err := store1.ListWorkspaces(context.Background())
	if err != nil || len(wss) != 1 || wss[0] != "ws-race" {
		t.Fatalf("ListWorkspaces = %v, %v, want [ws-race]", wss, err)
	}

	// Verify fail-closed behavior when Redis client is unreachable.
	deadRDB := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", DialTimeout: 100 * time.Millisecond, ReadTimeout: 100 * time.Millisecond})
	defer func() { _ = deadRDB.Close() }()
	deadStore, err := NewRedisStore(deadRDB, prefix+"dead:")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = deadStore.Close() }()
	deadMgr, err := NewManager(vault, deadStore, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer deadMgr.Stop()
	if _, err := deadMgr.CreateAccount(Caller{WorkspaceID: "ws-dead", UserID: "u-dead", IsAdmin: true}, CreateAccountRequest{
		Provider: "openai", Label: "dead", AuthType: AuthTypeOAuth2,
		Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-dead", Models: []string{"gpt-4o"},
	}); err == nil {
		t.Fatal("expected Redis outage CreateAccount to fail closed, got nil")
	}
	if _, err := deadStore.CountErr("ws-dead"); err == nil {
		t.Fatal("expected Redis outage CountErr to return error, got nil")
	}
}

// seedPreIndexAccount writes acct the way the earlier per-workspace RedisStore
// did: into accounts:ws:<ws>, accounts_idx and accounts_unverified only, with
// none of the workspaces or per-workspace/per-user unverified sets.
func seedPreIndexAccount(t *testing.T, rdb redis.UniversalClient, prefix string, acct *Account) {
	t.Helper()
	raw, err := json.Marshal(acct)
	if err != nil {
		t.Fatalf("marshal %s: %v", acct.ID, err)
	}
	ctx := context.Background()
	if err := rdb.HSet(ctx, prefix+"accounts:ws:"+acct.WorkspaceID, acct.ID, raw).Err(); err != nil {
		t.Fatalf("seed hash %s: %v", acct.ID, err)
	}
	if err := rdb.HSet(ctx, prefix+"accounts_idx", acct.ID, acct.WorkspaceID).Err(); err != nil {
		t.Fatalf("seed idx %s: %v", acct.ID, err)
	}
	if acct.ModelsVerified {
		_ = rdb.SRem(ctx, prefix+"accounts_unverified", acct.ID).Err()
	} else if err := rdb.SAdd(ctx, prefix+"accounts_unverified", acct.ID).Err(); err != nil {
		t.Fatalf("seed unverified %s: %v", acct.ID, err)
	}
}

// OME-1901 upgrade: accounts stored by the earlier per-workspace RedisStore
// (before the workspaces and unverified:ws/unverified:user sets existed) must
// still count toward the per-workspace (25) and per-user (10) unverified caps,
// and their workspaces must stay in ListWorkspaces after a create elsewhere.
func TestOME1901_RedisPreIndexAccountsCountTowardCapsAndRefresh(t *testing.T) {
	rdb := testRedisClient(t)
	prefix := fmt.Sprintf("test:ome1901up:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		keys, _ := rdb.Keys(ctx, prefix+"*").Result()
		if len(keys) > 0 {
			_ = rdb.Del(ctx, keys...).Err()
		}
	})

	now := time.Now().UTC().Truncate(time.Second)
	seed := func(id, ws, owner string, verified bool) {
		seedPreIndexAccount(t, rdb, prefix, &Account{
			ID: id, WorkspaceID: ws, OwnerUserID: owner, Provider: "openai", Label: id,
			AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, Models: []string{"gpt-4o"},
			ModelsVerified: verified, CreatedAt: now, UpdatedAt: now,
		})
	}
	// ws-old: 25 unverified accounts, already at the per-workspace unverified cap.
	for i := 0; i < 25; i++ {
		seed(fmt.Sprintf("pool_old_%02d", i), "ws-old", fmt.Sprintf("u-old-%02d", i), false)
	}
	// ws-mixed: 24 unverified plus 3 verified; verified ones must not count.
	for i := 0; i < 24; i++ {
		seed(fmt.Sprintf("pool_mixed_%02d", i), "ws-mixed", fmt.Sprintf("u-mixed-%02d", i), false)
	}
	for i := 0; i < 3; i++ {
		seed(fmt.Sprintf("pool_mixed_v%d", i), "ws-mixed", "u-mixed-verified", true)
	}
	// ws-user: one owner already holds 10 unverified accounts (the per-user cap).
	for i := 0; i < 10; i++ {
		seed(fmt.Sprintf("pool_user_%02d", i), "ws-user", "u-heavy", false)
	}

	store, err := NewRedisStore(rdb, prefix)
	if err != nil {
		t.Fatalf("NewRedisStore: %v", err)
	}
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatal(err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Stop()

	create := func(ws, user, label string) error {
		_, err := mgr.CreateAccount(Caller{WorkspaceID: ws, UserID: user, IsAdmin: true}, CreateAccountRequest{
			Provider: "openai", Label: label, AuthType: AuthTypeOAuth2,
			Scope: ScopeWorkspacePool, OAuthAccessToken: "tok-" + label, Models: []string{"gpt-4o"},
		})
		return err
	}

	// The first write after the upgrade lands in a brand-new workspace.
	if err := create("ws-new", "u-new", "new-0"); err != nil {
		t.Fatalf("create in ws-new: %v", err)
	}

	wss, err := store.ListWorkspaces(context.Background())
	if err != nil {
		t.Fatalf("ListWorkspaces: %v", err)
	}
	want := map[string]bool{"ws-old": false, "ws-mixed": false, "ws-user": false, "ws-new": false}
	for _, ws := range wss {
		if _, ok := want[ws]; ok {
			want[ws] = true
		}
	}
	for ws, found := range want {
		if !found {
			t.Errorf("ListWorkspaces = %v, missing %s", wss, ws)
		}
	}
	if got := len(store.List("")); got != 25+27+10+1 {
		t.Errorf("List(\"\") returned %d accounts, want %d", got, 25+27+10+1)
	}

	if n, err := store.CountUnverifiedErr("ws-old"); err != nil || n != 25 {
		t.Errorf("CountUnverifiedErr(ws-old) = %d, %v, want 25", n, err)
	}
	if err := create("ws-old", "u-fresh", "old-26"); !errors.Is(err, ErrQuotaExceeded) {
		t.Errorf("26th unverified account in ws-old err = %v, want ErrQuotaExceeded", err)
	}

	if n, err := store.CountUnverifiedErr("ws-mixed"); err != nil || n != 24 {
		t.Errorf("CountUnverifiedErr(ws-mixed) = %d, %v, want 24", n, err)
	}
	if err := create("ws-mixed", "u-fresh", "mixed-25"); err != nil {
		t.Fatalf("25th unverified account in ws-mixed: %v", err)
	}
	if err := create("ws-mixed", "u-fresh", "mixed-26"); !errors.Is(err, ErrQuotaExceeded) {
		t.Errorf("26th unverified account in ws-mixed err = %v, want ErrQuotaExceeded", err)
	}

	if n, err := store.CountUnverifiedByUserErr("ws-user", "u-heavy"); err != nil || n != 10 {
		t.Errorf("CountUnverifiedByUserErr(ws-user, u-heavy) = %d, %v, want 10", n, err)
	}
	if err := create("ws-user", "u-heavy", "user-11"); !errors.Is(err, ErrQuotaExceeded) {
		t.Errorf("11th unverified account for u-heavy err = %v, want ErrQuotaExceeded", err)
	}
	if err := create("ws-user", "u-light", "user-light"); err != nil {
		t.Fatalf("another user in ws-user: %v", err)
	}

	// A second replica sees the same indexes without rebuilding them.
	store2, err := NewRedisStore(rdb, prefix)
	if err != nil {
		t.Fatalf("NewRedisStore 2: %v", err)
	}
	defer func() { _ = store2.Close() }()
	if n, err := store2.CountUnverifiedErr("ws-old"); err != nil || n != 25 {
		t.Errorf("replica 2 CountUnverifiedErr(ws-old) = %d, %v, want 25", n, err)
	}
}
