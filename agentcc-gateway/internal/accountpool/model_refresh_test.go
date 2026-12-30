package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

var poolAdmin = Caller{WorkspaceID: "ws", UserID: "alice", IsAdmin: true}

func connectAccount(t *testing.T, mgr *Manager, provider string) string {
	t.Helper()
	view, err := mgr.CreateAccount(poolAdmin, CreateAccountRequest{Provider: provider, AuthType: AuthTypeOAuth2, OAuthAccessToken: "tok"})
	if err != nil {
		t.Fatal(err)
	}
	return view.ID
}

func storedAccount(t *testing.T, mgr *Manager, id string) *Account {
	t.Helper()
	a, ok := mgr.store.Get(id)
	if !ok {
		t.Fatalf("no account %s", id)
	}
	return a
}

func claudeList(ids ...string) string {
	entries := make([]string, len(ids))
	for i, id := range ids {
		entries[i] = fmt.Sprintf(`{"id":%q}`, id)
	}
	return `{"data":[` + strings.Join(entries, ",") + `]}`
}

func waitFor(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("timed out: %s", what)
		}
	}
}

// A provider that refuses keeps the list that was verified before, and shows why.
func TestAFailedReadKeepsTheVerifiedModels(t *testing.T) {
	for _, provider := range []string{"openai-codex", "anthropic"} {
		status := http.StatusOK
		mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(status)
			fmt.Fprint(w, claudeList("live-1", "live-2"))
		})
		id := connectAccount(t, mgr, provider)
		if out := mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, id)); !out.liveSynced {
			t.Fatalf("%s: %+v", provider, out)
		}
		mgr.forgetDiscoveredModels(id)
		status = http.StatusUnauthorized
		now := time.Now()
		mgr.now = func() time.Time { return now }
		if out := mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, id)); !out.failed || out.staticFallback {
			t.Errorf("%s: a 401 gives %+v", provider, out)
		}
		a := storedAccount(t, mgr, id)
		if !a.ModelsVerified || !slices.Equal(a.Models, []string{"live-1", "live-2"}) || !strings.Contains(a.LastModelsSyncError, "HTTP 401") ||
			a.ModelsSyncFailures != 1 || a.NextModelsAttemptAt == nil || !a.NextModelsAttemptAt.Equal(now.Add(6*time.Hour)) {
			t.Errorf("%s: account after a 401 = %+v", provider, a)
		}
	}
}

func TestModelsFailureWait(t *testing.T) {
	for _, tc := range []struct {
		failures, status int
		after, want      time.Duration
	}{
		{1, 0, 0, 5 * time.Minute}, {2, 500, 0, 15 * time.Minute}, {3, 0, 0, time.Hour}, {9, 0, 0, 6 * time.Hour},
		{1, 401, 0, 6 * time.Hour}, {1, 403, 0, 6 * time.Hour},
		{1, 429, time.Second, 15 * time.Minute}, {1, 429, time.Hour, time.Hour}, {1, 429, 99 * time.Hour, 6 * time.Hour},
	} {
		if got := modelsFailureWait(tc.failures, tc.status, tc.after); got != tc.want {
			t.Errorf("wait after %d failures, HTTP %d, Retry-After %s = %s, want %s", tc.failures, tc.status, tc.after, got, tc.want)
		}
	}
}

func TestModelsAreDueOncePerInterval(t *testing.T) {
	now := time.Now()
	at := func(d time.Duration) *time.Time { t := now.Add(d); return &t }
	const interval = 45 * time.Minute
	for i := range 200 {
		id := fmt.Sprintf("pool_%d", i)
		if modelsDue(&Account{ID: id, LastModelsAttemptAt: at(-35 * time.Minute)}, now, interval) {
			t.Errorf("%s is due after 35 minutes", id)
		}
		if !modelsDue(&Account{ID: id, LastModelsAttemptAt: at(-54 * time.Minute)}, now, interval) {
			t.Errorf("%s is not due after 54 minutes", id)
		}
	}
	for name, tc := range map[string]struct {
		a    Account
		want bool
	}{
		"never read":                 {Account{}, true},
		"read by an older gateway":   {Account{LastModelsSyncAt: at(-time.Minute)}, false},
		"waiting after a failure":    {Account{LastModelsAttemptAt: at(-3 * time.Hour), NextModelsAttemptAt: at(time.Hour)}, false},
		"waited long enough by then": {Account{LastModelsAttemptAt: at(-6 * time.Minute), NextModelsAttemptAt: at(-time.Minute)}, true},
	} {
		if got := modelsDue(&tc.a, now, interval); got != tc.want {
			t.Errorf("%s: due = %v", name, got)
		}
	}
}

// Most models gone at once is more likely a fault than a change: it must be seen twice.
func TestAListThatLosesMostModelsIsConfirmedFirst(t *testing.T) {
	for _, provider := range []string{"anthropic", "openai-codex"} { // Codex answers are kept for a while
		list := claudeList("m-1", "m-2", "m-3", "m-4", "m-5")
		mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, list) })
		id := connectAccount(t, mgr, provider)
		mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, id))
		mgr.forgetDiscoveredModels(id)

		list = claudeList("m-1", "m-2")
		out := mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, id))
		if a := storedAccount(t, mgr, id); !out.unconfirmed || out.failed || len(a.Models) != 5 || a.NextModelsAttemptAt == nil {
			t.Errorf("%s, first short list: %+v, account %+v", provider, out, a)
		}
		out = mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, id))
		if a := storedAccount(t, mgr, id); out.unconfirmed || !slices.Equal(a.Models, []string{"m-1", "m-2"}) || len(out.removed) != 3 || a.NextModelsAttemptAt != nil {
			t.Errorf("%s, second short list: %+v, account %+v", provider, out, a)
		}
	}
}

// The provider's old defaults were once saved as models that a person chose.
func TestOldDefaultsAreNoChoice(t *testing.T) {
	old := []string{"claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5", "claude-sonnet-4-5"}
	for name, tc := range map[string]struct {
		user []string
		want []string // the models after a read of claude-live
	}{
		"the defaults":            {old, []string{"claude-live"}},
		"the defaults and others": {append(slices.Clone(old), "my-custom-model"), append(slices.Clone(old), "my-custom-model", "claude-live")},
		"a choice":                {[]string{"claude-sonnet-4-5", "claude-opus-4-6"}, []string{"claude-sonnet-4-5", "claude-opus-4-6", "claude-live"}},
		"none":                    {nil, []string{"claude-live"}},
	} {
		mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, claudeList("claude-live")) })
		if err := mgr.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: "pool_1", Provider: "anthropic", AuthType: AuthTypeOAuth2, OAuthProvider: "anthropic-oauth",
			Models: append(slices.Clone(tc.user), "claude-old"), UserModels: tc.user, Credentials: CredentialMaterial{AccessToken: "tok"}}); err != nil {
			t.Fatal(err)
		}
		// As an account that an older gateway stored.
		if _, err := mgr.store.Update("pool_1", func(a *Account) error { a.UserModelsChecked = false; return nil }); err != nil {
			t.Fatal(err)
		}
		mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, "pool_1"))
		if a := storedAccount(t, mgr, "pool_1"); !slices.Equal(a.Models, tc.want) || a.ExplicitModels != (len(tc.want) > 1) {
			t.Errorf("%s: models = %v (explicit %v), want %v", name, a.Models, a.ExplicitModels, tc.want)
		}

		// Once: whoever chooses exactly these models afterwards keeps them.
		if _, err := mgr.UpdateAccount(poolAdmin, "pool_1", UpdateAccountRequest{Models: old}); name == "the defaults" && err == nil {
			mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, "pool_1"))
			if a := storedAccount(t, mgr, "pool_1"); len(a.Models) != 5 {
				t.Errorf("models chosen later = %v, want the 4 and the live one", a.Models)
			}
		}
	}
}

// Only a list that is exactly the old defaults is dropped, whatever the provider.
func TestOnlyExactOldDefaultsAreDropped(t *testing.T) {
	for name, a := range map[string]Account{
		"chatgpt":    {Provider: "openai", OAuthProvider: "openai-codex", AuthType: AuthTypeOAuth2},
		"anthropic":  {Provider: "anthropic", AuthType: AuthTypeOAuth2},
		"openrouter": {Provider: "openrouter", AuthType: AuthTypeOAuth2},
		"groq":       {Provider: "groq", AuthType: AuthTypeOAuth2},
	} {
		defaults := oldDefaultModels(&a)
		if len(defaults) < 2 {
			t.Fatalf("%s: old defaults = %v", name, defaults)
		}
		reversed := slices.Clone(defaults)
		slices.Reverse(reversed)
		for _, tc := range []struct {
			kind   string
			chosen []string
			keep   bool
		}{
			{"the defaults", defaults, false},
			{"the defaults in another order", reversed, false},
			{"the defaults and one more", append(slices.Clone(defaults), "my-custom-model"), true},
			{"some of the defaults", defaults[1:], true},
			{"another model", []string{"my-custom-model"}, true},
		} {
			got := a
			got.UserModels, got.ExplicitModels = slices.Clone(tc.chosen), true
			dropSavedDefaults(&got)
			want := tc.chosen
			if !tc.keep {
				want = nil
			}
			if !slices.Equal(got.UserModels, want) || got.ExplicitModels != tc.keep || !got.UserModelsChecked {
				t.Errorf("%s, %s: kept %v (explicit %v), want %v", name, tc.kind, got.UserModels, got.ExplicitModels, want)
			}
		}
	}
}

// A restored account keeps every model its owner chose, after any number of restores.
func TestRestoreKeepsAPersonsChoice(t *testing.T) {
	old := []string{"claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5", "claude-sonnet-4-5"}
	for name, chosen := range map[string][]string{
		"the defaults and one more": append(slices.Clone(old), "my-custom-model"),
		"exactly the defaults":      old,
		"one model":                 {"my-custom-model"},
	} {
		saved := chosen
		for restore := range 2 {
			mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, claudeList("claude-live")) })
			if err := mgr.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: "pool_1", Provider: "anthropic", AuthType: AuthTypeOAuth2, OAuthProvider: "anthropic-oauth",
				UserModels: saved, DiscoveredModels: []string{"claude-live"}, ModelsVerified: true, Credentials: CredentialMaterial{AccessToken: "tok"}}); err != nil {
				t.Fatal(err)
			}
			mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, "pool_1"))
			a := storedAccount(t, mgr, "pool_1")
			if want := append(slices.Clone(chosen), "claude-live"); !slices.Equal(a.UserModels, chosen) || !a.ExplicitModels || !slices.Equal(a.Models, want) {
				t.Errorf("%s, restore %d: chosen %v, served %v; want %v", name, restore+1, a.UserModels, a.Models, want)
			}
			saved = a.UserModels
		}
	}
}

func TestRestoreKeepsTheProvidersList(t *testing.T) {
	m, store := newRestoreManager(t)
	if err := m.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: "pool_1", Provider: "anthropic", AuthType: AuthTypeOAuth2,
		UserModels: []string{"claude-mine"}, DiscoveredModels: []string{"claude-a", "claude-b", "bad id"}, ModelsVerified: true, Credentials: CredentialMaterial{AccessToken: "tok"}}); err != nil {
		t.Fatal(err)
	}
	a, _ := store.Get("pool_1")
	if !a.ModelsVerified || !slices.Equal(a.DiscoveredModels, []string{"claude-a", "claude-b"}) || !slices.Equal(a.Models, []string{"claude-mine", "claude-a", "claude-b"}) {
		t.Errorf("restored account = %+v", a)
	}
	if err := m.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: "pool_2", Provider: "anthropic", AuthType: AuthTypeOAuth2,
		Models: []string{"claude-a"}, ModelsVerified: true, Credentials: CredentialMaterial{AccessToken: "tok"}}); err != nil {
		t.Fatal(err)
	}
	if a, _ := store.Get("pool_2"); a.ModelsVerified {
		t.Error("an account without a list of the provider is restored as verified")
	}
}

// Connecting an account answers with its live models. A slow or failing provider does not
// hold the connection up; its models go to the control plane later.
func TestConnectingAnAccountReadsItsModels(t *testing.T) {
	for name, tc := range map[string]struct {
		slow     bool
		failures int32
		sync     string
	}{
		"at once":       {sync: modelsSyncOK},
		"slow":          {slow: true, sync: modelsSyncPending},
		"second try":    {failures: 1, sync: modelsSyncPending},
		"keeps failing": {failures: 1 << 20, sync: modelsSyncPending},
	} {
		t.Run(name, func(t *testing.T) {
			release := make(chan struct{})
			var reads atomic.Int32
			mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/models" {
					http.NotFound(w, r)
					return
				}
				if reads.Add(1) <= tc.failures {
					w.WriteHeader(http.StatusBadGateway)
					return
				}
				if tc.slow {
					<-release
				}
				fmt.Fprint(w, claudeList("claude-live-1", "claude-live-2"))
			})
			mirrored := make(chan []string, 4)
			mgr.SetOnModelsDiscovered(func(_, _ string, models []string) { mirrored <- models })
			mgr.EnableUsageProbes()
			h := NewHTTPHandler(mgr, func(*http.Request) (Caller, error) { return poolAdmin, nil })
			rec := httptest.NewRecorder()
			start := time.Now()
			h.CreateAccount(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools", strings.NewReader(`{"provider":"anthropic","auth_type":"oauth2","oauth_access_token":"tok"}`)))
			var view AccountView
			if err := json.Unmarshal(rec.Body.Bytes(), &view); err != nil || rec.Code != http.StatusOK {
				t.Fatalf("HTTP %d %s", rec.Code, rec.Body)
			}
			if took := time.Since(start); took > connectDiscoveryWait+3*time.Second {
				t.Errorf("connecting took %s", took)
			}
			if view.ModelsSync != tc.sync || view.ModelsVerified != (tc.sync == modelsSyncOK) {
				t.Errorf("models_sync = %q, verified %v; want %q", view.ModelsSync, view.ModelsVerified, tc.sync)
			}
			close(release)
			if name == "keeps failing" {
				waitFor(t, "a second read", func() bool { return reads.Load() == 2 && storedAccount(t, mgr, view.ID).ModelsSyncFailures == 2 })
				return
			}
			waitFor(t, "the live models", func() bool { return storedAccount(t, mgr, view.ID).ModelsVerified })
			if tc.sync == modelsSyncPending {
				if got := <-mirrored; !slices.Equal(got, []string{"claude-live-1", "claude-live-2"}) {
					t.Errorf("mirrored %v", got)
				}
			} else if !slices.Equal(view.Models, []string{"claude-live-1", "claude-live-2"}) || len(mirrored) != 0 {
				t.Errorf("models %v, %d mirrored; the answer holds them already", view.Models, len(mirrored))
			}
		})
	}
}

// A list goes to the control plane until it is confirmed, and again when it changes.
func TestModelsAreMirroredUntilConfirmed(t *testing.T) {
	list := claudeList("m-1")
	mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, list) })
	var mirrored [][]string
	mgr.SetOnModelsDiscovered(func(_, _ string, models []string) { mirrored = append(mirrored, models) })
	id := connectAccount(t, mgr, "anthropic")
	read := func(want int) {
		t.Helper()
		mgr.mirrorModels(mgr.refreshSingleAccount(context.Background(), storedAccount(t, mgr, id)))
		if len(mirrored) != want {
			t.Fatalf("mirrored %d times, want %d", len(mirrored), want)
		}
	}
	read(1)
	read(2)
	mgr.ConfirmModelsMirrored(id, []string{"another"}) // an older list
	read(3)
	mgr.ConfirmModelsMirrored(id, []string{"m-1"})
	read(3)
	list = claudeList("m-1", "m-2")
	read(4)
}

// The scheduler refreshes what is due, a few at a time, and leaves a provider that
// limits the rate alone.
func TestDueAccountsAreRefreshed(t *testing.T) {
	var running, most, reads atomic.Int32
	limited := atomic.Bool{}
	mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
		n := running.Add(1)
		defer running.Add(-1)
		for m := most.Load(); n > m && !most.CompareAndSwap(m, n); m = most.Load() {
		}
		reads.Add(1)
		time.Sleep(10 * time.Millisecond)
		if limited.Load() {
			w.Header().Set("Retry-After", "1800")
			w.WriteHeader(http.StatusTooManyRequests)
			return
		}
		fmt.Fprint(w, claudeList("m-1"))
	})
	var clock atomic.Int64
	start := time.Now()
	mgr.now = func() time.Time { return start.Add(time.Duration(clock.Load())) }
	var ids []string
	for range 8 {
		ids = append(ids, connectAccount(t, mgr, "anthropic"))
	}
	paused := true
	if _, err := mgr.UpdateAccount(poolAdmin, ids[0], UpdateAccountRequest{Paused: &paused}); err != nil {
		t.Fatal(err)
	}
	refresh := func() int32 {
		reads.Store(0)
		mgr.refreshDueAccounts(context.Background(), 45*time.Minute, 5*time.Minute)
		return reads.Load()
	}
	if n := refresh(); n != 7 || most.Load() > maxRefreshesPerProvider {
		t.Errorf("%d reads with up to %d at once, want 7 and %d", n, most.Load(), maxRefreshesPerProvider)
	}
	if n := refresh(); n != 0 {
		t.Errorf("%d reads right after, want none", n)
	}
	clock.Store(int64(time.Hour))
	limited.Store(true)
	if n := refresh(); n < 1 || n > maxRefreshesPerProvider {
		t.Errorf("%d reads of a provider that limits the rate, want at most %d", n, maxRefreshesPerProvider)
	}
	health, _ := mgr.HealthSummary(poolAdmin)
	if !strings.Contains(health.LastModelsRefreshError, "HTTP 429") {
		t.Errorf("workspace error = %q", health.LastModelsRefreshError)
	}
}

func TestIntervalZeroTurnsTheRefreshOff(t *testing.T) {
	var reads atomic.Int32
	mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { reads.Add(1); fmt.Fprint(w, claudeList("m-1")) })
	connectAccount(t, mgr, "anthropic")
	mgr.StartModelRefreshTicker(context.Background(), 0)
	time.Sleep(50 * time.Millisecond)
	if reads.Load() != 0 {
		t.Error("the refresh runs with interval 0")
	}
}

// Two replicas on one Redis: one leads, renews its lease, and an account is read once.
func TestReplicasShareTheRefresh(t *testing.T) {
	rdb := testRedisClient(t)
	prefix := fmt.Sprintf("test:refresh:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		keys, _ := rdb.Keys(context.Background(), prefix+"*").Result()
		if len(keys) > 0 {
			_ = rdb.Del(context.Background(), keys...).Err()
		}
	})
	var reads atomic.Int32
	first := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { reads.Add(1); fmt.Fprint(w, claudeList("m-1")) })
	replica := func() *Manager {
		store, err := NewRedisStore(rdb, prefix)
		if err != nil {
			t.Fatal(err)
		}
		mgr, err := NewManager(first.vault, store, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(mgr.Stop)
		mgr.refreshClient, mgr.providerBaseOverrides = first.refreshClient, first.providerBaseOverrides
		return mgr
	}
	a, b := replica(), replica()
	id := connectAccount(t, a, "anthropic")
	var wg sync.WaitGroup
	for _, m := range []*Manager{a, b, a, b} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			m.refreshDueAccounts(context.Background(), 45*time.Minute, 5*time.Minute)
		}()
	}
	wg.Wait()
	if n := reads.Load(); n != 1 {
		t.Errorf("%d reads of one account by two replicas, want 1", n)
	}
	ctx := context.Background()
	if ok, err := a.store.(*RedisStore).TryAcquireRefreshLeader(ctx, "x", time.Minute); err != nil || ok {
		t.Errorf("a third replica takes the lease: %v, %v", ok, err)
	}
	if ok, _ := a.shared.AcquireLock(ctx, "l", "one", time.Minute); !ok {
		t.Fatal("lock not taken")
	}
	if ok, _ := b.shared.AcquireLock(ctx, "l", "two", time.Minute); ok {
		t.Error("two owners of one lock")
	}
	b.shared.ReleaseLock(ctx, "l", "two")
	if ok, _ := a.shared.AcquireLock(ctx, "l", "one", time.Minute); !ok {
		t.Error("the owner cannot renew its lock")
	}
	a.shared.ReleaseLock(ctx, "l", "one")
	if ok, _ := b.shared.AcquireLock(ctx, "l", "two", time.Minute); !ok {
		t.Error("a released lock is still held")
	}

	// A rest ends on both replicas, and a usage reading of one is seen by the other.
	b.quota.SetCooldown(id, time.Minute, "rate_limited_429")
	a.store.(RestBroadcaster).PublishRestCleared(id)
	waitFor(t, "the rest to end on the other replica", func() bool { return !b.quota.IsCooling(id) })
	a.shareUsage(id, UsageProbeUpdate{Windows: []QuotaWindow{{Name: "5h", UsedPct: 37}}, SyncedAt: time.Now()})
	if view, err := b.GetAccount(poolAdmin, id); err != nil || len(view.Quota.Windows) != 1 || view.Quota.Windows[0].UsedPct != 37 {
		t.Errorf("usage on the other replica = %+v, %v", view, err)
	}
}

// One account's refresh renews the token only when it must, and one failure does not hide
// the rest.
func TestRefreshAccount(t *testing.T) {
	usage := http.StatusOK
	var tokens atomic.Int32
	mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/models":
			fmt.Fprint(w, claudeList("m-1", "m-2"))
		case "/api/oauth/usage":
			w.WriteHeader(usage)
			fmt.Fprint(w, `{"five_hour":{"utilization":10,"resets_at":"2099-01-01T00:00:00Z"}}`)
		case "/token":
			tokens.Add(1)
			fmt.Fprint(w, `{"access_token":"tok-new","refresh_token":"rt-new","expires_in":3600}`)
		}
	})
	restore := func(id string, expires time.Duration) {
		t.Helper()
		at := time.Now().Add(expires)
		if err := mgr.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: id, Provider: "anthropic", AuthType: AuthTypeOAuth2, OAuthProvider: "anthropic-oauth", Scope: ScopePersonal,
			Credentials: CredentialMaterial{AccessToken: "tok", RefreshToken: "rt", ExpiresAt: &at, TokenURL: mgr.providerBaseOverrides["anthropic"] + "/token"}}); err != nil {
			t.Fatal(err)
		}
	}
	h := NewHTTPHandler(mgr, func(*http.Request) (Caller, error) { return poolAdmin, nil })
	h.SetTrustedAdminCheck(func(r *http.Request) bool { return r.Header.Get("X-Trusted") != "" })
	refresh := func(id string, mirror bool) (AccountRefreshResult, string) {
		t.Helper()
		req := httptest.NewRequest(http.MethodPost, "/-/account-pools/"+id+"/refresh", nil)
		req.Header.Set(HeaderMirrorCredentials, "1")
		if mirror {
			req.Header.Set("X-Trusted", "1")
		}
		rec := httptest.NewRecorder()
		h.RefreshAccount(rec, req)
		var res AccountRefreshResult
		if err := json.Unmarshal(rec.Body.Bytes(), &res); err != nil || rec.Code != http.StatusOK {
			t.Fatalf("HTTP %d %s", rec.Code, rec.Body)
		}
		return res, rec.Body.String()
	}

	restore("pool_far", 24*time.Hour)
	res, _ := refresh("pool_far", true)
	if tokens.Load() != 0 || res.Credentials != "ok" || res.MirrorCredentials != nil || res.Models.Status != "ok" || res.Models.Count != 2 || len(res.Models.Added) != 2 || res.Usage.Status != "ok" || !res.Account.ModelsVerified {
		t.Errorf("refresh = %+v after %d token calls", res, tokens.Load())
	}

	var mirrored atomic.Int32
	mgr.SetOnCredentialsRefreshed(func(string, string, CredentialMaterial) { mirrored.Add(1) })
	usage = http.StatusTooManyRequests
	restore("pool_near", time.Minute)
	res, body := refresh("pool_near", false)
	if tokens.Load() != 1 || mirrored.Load() != 1 || res.Credentials != "renewed" || res.Models.Status != "ok" || res.Usage.Status != "failed" || !strings.Contains(res.Usage.Error, "HTTP 429") {
		t.Errorf("refresh = %+v after %d token calls, %d mirrored", res, tokens.Load(), mirrored.Load())
	}
	if strings.Contains(body, "tok-new") || strings.Contains(body, "rt-new") {
		t.Errorf("the answer shows a token: %s", body)
	}
	restore("pool_near2", time.Minute)
	if res, _ = refresh("pool_near2", true); res.MirrorCredentials == nil || res.MirrorCredentials.RefreshToken != "rt-new" {
		t.Errorf("the control plane gets %+v", res.MirrorCredentials)
	}

	member := Caller{WorkspaceID: "ws", UserID: "bob"}
	if _, err := mgr.RefreshAccount(context.Background(), member, "pool_far"); !errors.Is(err, ErrForbidden) {
		t.Errorf("another member's refresh: %v", err)
	}
	if _, err := mgr.RefreshAccount(context.Background(), Caller{WorkspaceID: "other", UserID: "alice", IsAdmin: true}, "pool_far"); !errors.Is(err, ErrNotFound) {
		t.Errorf("another workspace's refresh: %v", err)
	}
}

// A token that the background renews goes to the control plane: the one it holds is spent.
func TestABackgroundRenewalIsMirrored(t *testing.T) {
	mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/token" {
			fmt.Fprint(w, `{"access_token":"tok-new","refresh_token":"rt-new","expires_in":3600}`)
			return
		}
		fmt.Fprint(w, claudeList("m-1"))
	})
	at := time.Now().Add(time.Minute)
	if err := mgr.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: "pool_1", Provider: "anthropic", AuthType: AuthTypeOAuth2,
		Credentials: CredentialMaterial{AccessToken: "tok", RefreshToken: "rt", ExpiresAt: &at, TokenURL: mgr.providerBaseOverrides["anthropic"] + "/token"}}); err != nil {
		t.Fatal(err)
	}
	var got CredentialMaterial
	changed := 0
	mgr.SetOnCredentialsRefreshed(func(_, _ string, mat CredentialMaterial) { got = mat })
	mgr.SetOnAccountChanged(func(string, string) { changed++ })
	mgr.refreshDueAccounts(context.Background(), 45*time.Minute, 5*time.Minute)
	if got.AccessToken != "tok-new" || got.RefreshToken != "rt-new" || changed != 1 {
		t.Errorf("mirrored %q, %q; %d changes", got.AccessToken, got.RefreshToken, changed)
	}
	if latest, ok := mgr.LatestCredentials("ws", "pool_1"); !ok || latest.RefreshToken != "rt-new" {
		t.Errorf("LatestCredentials = %+v, %v", latest.RefreshToken, ok)
	}
}
