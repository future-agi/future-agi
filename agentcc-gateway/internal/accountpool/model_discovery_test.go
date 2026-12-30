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
	mgr.providerBaseOverrides = map[string]string{"openai-codex": srv.URL, "codex-usage": srv.URL, "openrouter": srv.URL, "anthropic": srv.URL, "anthropic-usage": srv.URL, "google": srv.URL, "xai": srv.URL}
	return mgr
}

// Codex's list holds the models a client may offer and internal ones it must not. What
// supported_in_api says is about API keys, and a list with nothing to offer is an error.
func TestCodexDiscoveryLeavesOutHiddenModels(t *testing.T) {
	const hidden = `{"slug":"codex-auto-review","visibility":"hide","supported_in_api":true}`
	for name, tc := range map[string]struct {
		list     string
		want     []string
		filtered int
		err      string
	}{
		"hidden ones": {
			list: `{"models":[` + hidden + `,{"slug":"gpt-5.3-codex","visibility":"list","supported_in_api":true},{"slug":"gpt-5.4"},{"slug":"gpt-web-only","visibility":"list","supported_in_api":false},{"slug":"gpt-internal","visibility":"HIDE"},{"slug":"gpt-none","visibility":"none"}]}`,
			want: []string{"gpt-5.3-codex", "gpt-5.4", "gpt-web-only"}, filtered: 3,
		},
		"only a hidden one": {list: `{"models":[` + hidden + `]}`, err: "codex models returned no valid model IDs"},
	} {
		t.Run(name, func(t *testing.T) {
			var asked atomic.Value
			mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
				asked.Store(r.URL.Query().Get("client_version") + " " + r.Header.Get("User-Agent"))
				fmt.Fprint(w, tc.list)
			})
			acct := &Account{ID: "codex", Provider: "openai", OAuthProvider: "openai-codex", AuthType: AuthTypeOAuth2}
			got, err := mgr.discoverModels(context.Background(), acct, CredentialMaterial{AccessToken: "tok"})
			if !slices.Equal(got.Models, tc.want) || got.Static || got.Filtered != tc.filtered || errText(err) != tc.err {
				t.Errorf("discoverModels = %+v, %v; want %v, %d filtered, error %q", got, err, tc.want, tc.filtered, tc.err)
			}
			if want := "0.180.0 codex_cli_rs/0.180.0"; asked.Load() != want {
				t.Errorf("asked as %q, want %q", asked.Load(), want)
			}
		})
	}
}

func errText(err error) string {
	if err == nil {
		return ""
	}
	return err.Error()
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
			got, err := mgr.discoverModels(context.Background(), acct, CredentialMaterial{AccessToken: "tok"})
			if want := []string{"vendor/model-1", "vendor/model-2", "vendor/model-3"}; err != nil || !slices.Equal(got.Models, want) {
				t.Errorf("models = %+v, %v; want %v", got, err, want)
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

func discover(t *testing.T, mgr *Manager, provider string) discoveryResult {
	t.Helper()
	res, err := mgr.discoverModels(context.Background(), &Account{ID: provider, Provider: provider, AuthType: AuthTypeOAuth2}, CredentialMaterial{AccessToken: "tok"})
	if err != nil {
		t.Fatal(err)
	}
	return res
}

// OpenRouter lists models that no chat can use. They are left out before the list is cut.
func TestOpenRouterKeepsOnlyChatModels(t *testing.T) {
	const chat = `"endpoints":["/api/v1/chat/completions","/api/v1/messages"]`
	mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"data":[
			{"id":"a/batch:batch","endpoints":["/api/v1/batches"],"architecture":{"output_modalities":["text"]}},
			{"id":"a/old:batch"},
			{"id":"a/speaks",`+chat+`,"architecture":{"output_modalities":["text","audio"]}},
			{"id":"a/films",`+chat+`,"architecture":{"output_modalities":["text","video"]}},
			{"id":"a/draws","endpoints":["/api/v1/chat/completions","/api/v1/images"],"architecture":{"output_modalities":["text","image"]}},
			{"id":"~a/latest",`+chat+`},
			{"id":"a/chat",`+chat+`,"architecture":{"output_modalities":["text"]}},
			{"id":"openrouter/auto",`+chat+`,"architecture":{"output_modalities":["text","image"]}},
			{"id":"a/plain"}]}`)
	})
	got := discover(t, mgr, "openrouter")
	if want := []string{"a/chat", "openrouter/auto", "a/plain"}; !slices.Equal(got.Models, want) || got.Filtered != 6 || got.Truncated {
		t.Errorf("discoverModels = %+v, want %v and 6 filtered", got, want)
	}
}

// openrouter/auto stays however far down the list it is, and an account serves it.
func TestOpenRouterAutoIsNeverCut(t *testing.T) {
	for _, before := range []int{0, 127, 128, 300, 511, 512, 700} {
		var list []string
		for i := range 800 {
			if i == before {
				list = append(list, `{"id":"openrouter/auto"}`)
			}
			list = append(list, fmt.Sprintf(`{"id":"vendor/model-%d"},{"id":"vendor/model-%d:batch"}`, i, i))
		}
		mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprint(w, `{"data":[`+strings.Join(list, ",")+`]}`)
		})
		admin := Caller{WorkspaceID: "ws", UserID: "alice", IsAdmin: true}
		view, err := mgr.CreateAccount(admin, CreateAccountRequest{Provider: "openrouter", AuthType: AuthTypeOAuth2, OAuthAccessToken: "tok"})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := mgr.RefreshModels(context.Background(), admin); err != nil {
			t.Fatal(err)
		}
		view, _ = mgr.GetAccount(admin, view.ID)
		if len(view.Models) != maxDiscoveredModels || !view.ModelsTruncated || view.ModelsFiltered != 800 {
			t.Errorf("auto after %d: %d models, truncated %v, %d filtered", before, len(view.Models), view.ModelsTruncated, view.ModelsFiltered)
		}
		sel, err := mgr.Select(context.Background(), admin, SelectRequest{Model: "openrouter/auto"})
		if err != nil || sel.Account.ID != view.ID {
			t.Errorf("auto after %d models: Select = %v, %v", before, sel, err)
		}
	}
}

// Anthropic and Gemini give their lists in pages. All of them are read, or none.
func TestDiscoveryReadsEveryPage(t *testing.T) {
	var asked []string
	fail := false
	mgr := discoveryManager(t, func(w http.ResponseWriter, r *http.Request) {
		asked = append(asked, r.URL.RawQuery)
		switch q := r.URL.Query(); {
		case fail && len(asked) > 1:
			w.WriteHeader(http.StatusInternalServerError)
		case q.Get("limit") != "" && q.Get("after_id") == "":
			fmt.Fprint(w, `{"data":[{"id":"claude-a"},{"id":"claude-b"}],"has_more":true,"last_id":"claude-b"}`)
		case q.Get("limit") != "":
			fmt.Fprint(w, `{"data":[{"id":"claude-c"}],"has_more":false,"last_id":"claude-c"}`)
		case q.Get("pageToken") == "":
			fmt.Fprint(w, `{"models":[{"name":"models/gemini-a","supportedGenerationMethods":["generateContent"]},{"name":"models/embed-a","supportedGenerationMethods":["embedContent"]}],"nextPageToken":"p2"}`)
		default:
			fmt.Fprint(w, `{"models":[{"name":"models/gemini-b","supportedGenerationMethods":["countTokens","generateContent"]}]}`)
		}
	})
	if got := discover(t, mgr, "anthropic"); !slices.Equal(got.Models, []string{"claude-a", "claude-b", "claude-c"}) ||
		!slices.Equal(asked, []string{"limit=1000", "after_id=claude-b&limit=1000"}) {
		t.Errorf("anthropic = %+v, asked %q", got, asked)
	}
	asked = nil
	if got := discover(t, mgr, "google"); !slices.Equal(got.Models, []string{"gemini-a", "gemini-b"}) || got.Filtered != 1 ||
		!slices.Equal(asked, []string{"pageSize=1000", "pageSize=1000&pageToken=p2"}) {
		t.Errorf("google = %+v, asked %q", got, asked)
	}
	asked, fail = nil, true
	if got, err := mgr.discoverModels(context.Background(), &Account{ID: "a", Provider: "anthropic", AuthType: AuthTypeOAuth2}, CredentialMaterial{AccessToken: "tok"}); err == nil || len(got.Models) != 0 {
		t.Errorf("a failed second page gives %+v, %v; want only an error", got, err)
	}
}

func TestDiscoveryLeavesOutKnownModelsOfOtherKinds(t *testing.T) {
	mgr := discoveryManager(t, func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"data":[{"id":"grok-4.7"},{"id":"text-embedding-3-small"},{"id":"brand-new-model"}]}`)
	})
	if got := discover(t, mgr, "xai"); !slices.Equal(got.Models, []string{"grok-4.7", "brand-new-model"}) || got.Filtered != 1 {
		t.Errorf("discoverModels = %+v", got)
	}
}
