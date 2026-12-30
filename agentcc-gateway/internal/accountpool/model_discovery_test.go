package accountpool

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// discoveryManager is a manager whose calls to every provider go to handler.
func discoveryManager(t *testing.T, handler http.HandlerFunc) *Manager {
	t.Helper()
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(mgr.Stop)
	mgr.refreshClient = srv.Client()
	mgr.providerBaseOverrides = map[string]string{"openai-codex": srv.URL, "codex-usage": srv.URL, "openrouter": srv.URL}
	return mgr
}

// Codex's list holds the models a client may offer and internal ones it must not. A list
// with nothing to offer gives the static models, never the internal ones.
func TestCodexDiscoveryLeavesOutHiddenModels(t *testing.T) {
	const hidden = `{"slug":"codex-auto-review","visibility":"hide","supported_in_api":true}`
	for name, tc := range map[string]struct {
		list     string
		want     []string
		fallback bool
	}{
		"hidden and unsupported ones": {
			list: `{"models":[` + hidden + `,{"slug":"gpt-5.3-codex","visibility":"list","supported_in_api":true},{"slug":"gpt-5.4"},{"slug":"gpt-web-only","visibility":"list","supported_in_api":false},{"slug":"gpt-internal","visibility":"HIDE"}]}`,
			want: []string{"gpt-5.3-codex", "gpt-5.4"},
		},
		"only a hidden one": {list: `{"models":[` + hidden + `]}`, want: codexFallbackModels(), fallback: true},
	} {
		t.Run(name, func(t *testing.T) {
			var asked atomic.Value
			mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
				asked.Store(r.URL.Query().Get("client_version") + " " + r.Header.Get("User-Agent"))
				fmt.Fprint(w, tc.list)
			})
			acct := &Account{ID: "codex", Provider: "openai", OAuthProvider: "openai-codex", AuthType: AuthTypeOAuth2}
			got, fallback, _ := mgr.fetchLiveProviderModelsWithCreds(context.Background(), acct, CredentialMaterial{AccessToken: "tok"})
			if !slices.Equal(got, tc.want) || fallback != tc.fallback {
				t.Errorf("models = %v (static %v), want %v (static %v)", got, fallback, tc.want, tc.fallback)
			}
			if want := "0.180.0 codex_cli_rs/0.180.0"; asked.Load() != want {
				t.Errorf("asked as %q, want %q", asked.Load(), want)
			}
		})
	}
}

func TestCodexClientVersionOverride(t *testing.T) {
	for set, want := range map[string]string{
		"": defaultCodexClientVersion, " 0.191.2 ": "0.191.2", "1.0.0-alpha.3": "1.0.0-alpha.3",
		"latest": defaultCodexClientVersion, "0.1&x=y": defaultCodexClientVersion, "0.1.0\r\nX-Evil: 1": defaultCodexClientVersion,
	} {
		t.Setenv("AGENTCC_CODEX_CLIENT_VERSION", set)
		if got := codexUserAgent(); got != "codex_cli_rs/"+want {
			t.Errorf("with %q: User-Agent %q, want version %s", set, got, want)
		}
		if got := codexModelsURL("https://x"); got != "https://x/backend-api/codex/models?client_version="+want {
			t.Errorf("with %q: %s", set, got)
		}
	}
}

// A provider's list of models can be over a megabyte, as OpenRouter's is.
func TestDiscoveryReadsALargeModelList(t *testing.T) {
	list := func(id string) string {
		filler, _ := json.Marshal(strings.Repeat("d", 300<<10))
		return fmt.Sprintf(`{"data":[{"id":"%s-1","description":%s},{"id":"%s-2","description":%s},{"id":"%s-3","description":%s}]}`, id, filler, id, filler, id, filler)
	}
	for name, acct := range map[string]*Account{
		"openrouter": {ID: "or", Provider: "openrouter", OAuthProvider: "openrouter-oauth", AuthType: AuthTypeOAuth2},
		"codex":      {ID: "cx", Provider: "openai", OAuthProvider: "openai-codex", AuthType: AuthTypeOAuth2},
	} {
		t.Run(name, func(t *testing.T) {
			mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, list("vendor/model")) })
			got, fallback, err := mgr.fetchLiveProviderModelsWithCreds(context.Background(), acct, CredentialMaterial{AccessToken: "tok"})
			if want := []string{"vendor/model-1", "vendor/model-2", "vendor/model-3"}; err != nil || fallback || !slices.Equal(got, want) {
				t.Errorf("models = %v (static %v), %v; want %v", got, fallback, err, want)
			}
		})
	}
}

// A connected account's live usage is read without anyone asking for it, once the gateway
// serves. The connection does not wait for that.
func TestConnectingAnAccountReadsItsUsage(t *testing.T) {
	var probes atomic.Int32
	release := make(chan struct{})
	mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/backend-api/wham/usage" {
			http.NotFound(w, r)
			return
		}
		probes.Add(1)
		<-release
		fmt.Fprint(w, `{"plan_type":"pro","rate_limit":{"allowed":true,"primary_window":{"used_percent":12,"limit_window_seconds":18000,"reset_after_seconds":900}}}`)
	})
	caller := Caller{WorkspaceID: "ws-probe", UserID: "alice", IsAdmin: true}
	connect := func() string {
		view, err := mgr.CreateAccountFromOAuth(&oauthPendingState{WorkspaceID: caller.WorkspaceID, OwnerUserID: caller.UserID, Provider: "openai-codex", TargetProv: "openai", Scope: ScopePersonal},
			CredentialMaterial{AccessToken: "tok"})
		if err != nil {
			t.Fatal(err)
		}
		return view.ID
	}
	connect()
	time.Sleep(50 * time.Millisecond)
	if n := probes.Load(); n != 0 {
		t.Fatalf("%d usage probes before the gateway serves, want none", n)
	}

	mgr.EnableUsageProbes()
	id := connect() // returns while the probe is held
	close(release)
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		view, err := mgr.GetAccount(caller, id)
		if err != nil {
			t.Fatal(err)
		}
		if len(view.Quota.Windows) == 1 && view.Quota.Windows[0].UsedPct == 12 && view.Quota.PlanType == "pro" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("no live usage after connecting: %+v", view.Quota)
		}
	}
	if n := probes.Load(); n != 1 {
		t.Errorf("%d usage probes for one connection, want 1", n)
	}
}
