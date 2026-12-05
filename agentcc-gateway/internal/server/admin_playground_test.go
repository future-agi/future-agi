package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const playgroundPath = "/-/orgs/keyword-org/playground"
const playgroundAdmin = "synthetic-keyword-admin"
const playgroundProviders = `"providers":{"openai":{"enabled":true,"api_key":"fixture","models":["gpt-5.5"]}}`

func playgroundBody(prompt, extraConfig string) string {
	return fmt.Sprintf(`{"prompt":%q,"model":"gpt-5.5","system_prompt":"Be brief.","config":{%s%s}}`, prompt, playgroundProviders, extraConfig)
}

func playgroundPost(h http.Handler, body, admin string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, playgroundPath, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+admin)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func assertPlaygroundPrompt(t *testing.T, f *keywordR2Fixture, n int) {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.bodies) != n {
		t.Fatalf("upstream calls = %d, want %d", len(f.bodies), n)
	}
	for _, body := range f.bodies {
		var chat struct {
			Messages []struct{ Role, Content string }
		}
		if err := json.Unmarshal(body, &chat); err != nil || len(chat.Messages) != 2 ||
			chat.Messages[0].Role != "system" || chat.Messages[0].Content != "Be brief." ||
			chat.Messages[1].Role != "user" || chat.Messages[1].Content != "hello" {
			t.Fatal("provider did not receive the original system and user messages")
		}
	}
}

func TestPlaygroundOnEitherReplica(t *testing.T) {
	a, b := newKeywordR2Fixture(t), newKeywordR2Fixture(t)
	for _, pair := range [][2]*keywordR2Fixture{{a, b}, {b, a}} {
		other, run := pair[0], pair[1]
		beforeOther, beforeRun := other.count(), run.count()
		w := playgroundPost(run.gateway.Config.Handler, playgroundBody("hello", ""), playgroundAdmin)
		if w.Code != http.StatusOK || w.Header().Get("X-Playground-Chat") != "1" || w.Header().Get("X-Agentcc-Guardrail-Triggered") == "true" {
			t.Fatalf("passing playground: status %d", w.Code)
		}
		// This replica now has permissive config. Its next chat must use
		// the active org's new block, not whatever the other replica loaded.
		block := `,"guardrails":{"checks":{"keyword-blocklist":{"enabled":true,"action":"block","config":{"words":["restricted"]}}}}`
		w = playgroundPost(run.gateway.Config.Handler, playgroundBody("restricted", block), playgroundAdmin)
		if w.Code != http.StatusForbidden || w.Header().Get("X-Playground-Chat") != "1" {
			t.Fatalf("blocking playground: status %d", w.Code)
		}
		// No active Django config means no push, not an empty config overwrite.
		w = playgroundPost(run.gateway.Config.Handler, `{"model":"gpt-5.5","prompt":"restricted"}`, playgroundAdmin)
		if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "content_blocked") {
			t.Fatalf("chat without a config: status %d", w.Code)
		}
		assertPlaygroundPrompt(t, run, beforeRun+1)
		assertPlaygroundPrompt(t, other, beforeOther)
	}
}

func TestPlaygroundKeySurvivesRefreshOnlyUntilDispatchReturns(t *testing.T) {
	for _, canceled := range []bool{false, true} {
		f := newKeywordR2Fixture(t)
		srv, keys := f.server, f.server.keyStore
		ctx, cancel := context.WithCancel(context.Background())
		t.Cleanup(cancel)
		var raw, id string
		dispatch := srv.httpServer.Handler
		srv.httpServer.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/v1/chat/completions" {
				raw = strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
				keys.SyncFromHashes([]auth.SyncedKey{{ID: "other", KeyHash: auth.HashKey("other")}})
				k := keys.Authenticate(raw)
				if raw == playgroundAdmin || k == nil || k.Owner != "playground" || k.Metadata["org_id"] != "keyword-org" ||
					k.Metadata["purpose"] != "playground-testing" || k.Metadata["allow_policy_override"] != "true" {
					t.Fatal("wrong credential after refresh")
				}
				id = k.ID
				for _, listed := range keys.List() {
					if listed.ID == id {
						t.Fatal("temporary credential listed")
					}
				}
				if r.RemoteAddr != "192.0.2.1:1234" || r.Header.Get("X-Forwarded-For") != "192.0.2.2" ||
					r.Header.Get("Cache-Control") != "no-store" || r.Header.Get("X-Agentcc-Metadata") != "" {
					t.Fatal("incorrect inner request headers or peer")
				}
				if canceled {
					cancel()
					if r.Context().Err() != context.Canceled {
						t.Fatal("inner request did not inherit cancellation")
					}
					w.WriteHeader(http.StatusRequestTimeout)
					return
				}
			}
			dispatch.ServeHTTP(w, r)
		})
		r := httptest.NewRequest(http.MethodPost, playgroundPath, strings.NewReader(playgroundBody("hello", ""))).WithContext(ctx)
		r.RemoteAddr = "192.0.2.1:1234"
		r.Header.Set("X-Forwarded-For", "192.0.2.2")
		r.Header.Set("X-Agentcc-Metadata", "outer-only")
		r.Header.Set("Authorization", "Bearer "+playgroundAdmin)
		w := httptest.NewRecorder()
		dispatch.ServeHTTP(w, r)
		if id == "" || keys.Get(id) != nil || keys.Lookup(raw) != nil {
			t.Fatal("temporary credential was not released from both indexes")
		}
		if canceled {
			if w.Code != http.StatusRequestTimeout || f.count() != 0 {
				t.Fatal("unexpected canceled dispatch")
			}
		} else if w.Code != http.StatusOK || f.count() != 1 {
			t.Fatalf("status %d after key refresh; provider calls %d", w.Code, f.count())
		}
	}
}

func TestPlaygroundSetupErrorsAreNotChatVerdicts(t *testing.T) {
	f := newKeywordR2Fixture(t)
	for _, tc := range []struct {
		body, admin string
		want        int
	}{
		{playgroundBody("hello", ""), "", http.StatusUnauthorized},
		{playgroundBody("hello", `,"not_a_config_field":true`), playgroundAdmin, http.StatusBadRequest},
		{playgroundBody("hello", "") + "{}", playgroundAdmin, http.StatusBadRequest},
	} {
		w := playgroundPost(f.gateway.Config.Handler, tc.body, tc.admin)
		if w.Code != tc.want || w.Header().Get("X-Playground-Chat") != "" || f.count() != 0 {
			t.Fatalf("setup error status %d, want %d without a chat", w.Code, tc.want)
		}
	}
}

// Companion to the Django API regression. Its caller starts this test binary,
// reads the loopback Service URL and closes stdin after the verdict.
func TestPlaygroundDjangoReplicaPair(t *testing.T) {
	dest := os.Getenv("PLAYGROUND_TEST_DESTINATION")
	if dest != "A" && dest != "B" {
		t.Skip("started by the Django replica test")
	}
	a, b := newKeywordR2Fixture(t), newKeywordR2Fixture(t)
	setup, run := a, b
	if dest == "A" {
		setup, run = b, a
	}
	drift := os.Getenv("PLAYGROUND_TEST_CASE") == "config"
	if drift {
		// The chat replica already serves this org with a permissive config.
		path := "/-/orgs/" + os.Getenv("PLAYGROUND_TEST_ORG") + "/config"
		code, _ := run.call(t, http.MethodPut, path, playgroundAdmin, json.RawMessage("{"+playgroundProviders+"}"))
		if code != http.StatusOK {
			t.Fatal("could not seed the previous org config")
		}
	}
	var compound, split atomic.Int32
	service := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		target := setup // standalone create/config requests land on the opposite replica
		switch {
		case strings.HasSuffix(r.URL.Path, "/playground"):
			compound.Add(1)
			target = run
		case r.URL.Path == "/v1/chat/completions" || (drift && strings.HasPrefix(r.URL.Path, "/-/keys")):
			split.Add(1)
			target = run
		default:
			split.Add(1)
		}
		target.gateway.Config.Handler.ServeHTTP(w, r)
	}))
	defer service.Close()
	fmt.Println("PLAYGROUND_SERVICE", service.URL)
	_, _ = io.Copy(io.Discard, os.Stdin)
	if compound.Load() != 1 || split.Load() != 0 {
		t.Fatalf("compound calls %d, split calls %d", compound.Load(), split.Load())
	}
	assertPlaygroundPrompt(t, setup, 0)
	wantCalls := 1
	if drift {
		wantCalls = 0
	}
	assertPlaygroundPrompt(t, run, wantCalls)
}

func TestPlaygroundPinsConfigAcrossBulkRefresh(t *testing.T) {
	const pre = `,"guardrails":{"checks":{"keyword-blocklist":{"enabled":true,"action":"block","config":{"words":["restricted"]}}}}`
	const post = `,"guardrails":{"checks":{"runtime-post":{"enabled":true,"action":"block"}}}`
	for _, tc := range []struct {
		name, submitted, stale string
		status, calls          int
	}{
		{"block input", pre, "", http.StatusForbidden, 0},
		{"block output", post, "", http.StatusForbidden, 1},
		{"allow", "", pre, http.StatusOK, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newKeywordR2FixtureWith(t, nil, func(w http.ResponseWriter, r *http.Request) {
				if strings.HasPrefix(r.URL.Path, "/old/") {
					http.Error(w, "wrong provider instance", http.StatusBadGateway)
					return
				}
				fmt.Fprint(w, `{"model":"gpt-5.5","choices":[{"message":{"role":"assistant","content":"runtime-sensitive"}}]}`)
			})
			// The sync's response already exists before the playground POST. Finish
			// applying it only after playground setup and before HTTP admission.
			var stale tenant.OrgConfig
			if err := json.Unmarshal([]byte("{"+playgroundProviders+tc.stale+"}"), &stale); err != nil {
				t.Fatal("invalid test config")
			}
			prefix := "/old"
			pc := stale.Providers["openai"]
			pc.APIPathPrefix = &prefix
			const org = "keyword-org"
			srv := f.server
			dispatch := srv.httpServer.Handler
			srv.httpServer.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				srv.TenantStore.MergeBulk(map[string]*tenant.OrgConfig{org: &stale}, map[string]struct{}{org: {}})
				if _, err := srv.OrgProviderCache.GetOrCreateWithTenantConfig(org, "openai", pc.APIKey, pc); err != nil {
					t.Fatal("could not prime stale provider instance")
				}
				dispatch.ServeHTTP(w, r)
			})
			w := playgroundPost(dispatch, playgroundBody("restricted", tc.submitted), playgroundAdmin)
			if w.Code != tc.status || f.count() != tc.calls || srv.TenantStore.Get(org) != &stale {
				t.Fatalf("status=%d calls=%d, want %d/%d without rolling back the sync", w.Code, f.count(), tc.status, tc.calls)
			}
			if tc.status == http.StatusForbidden && !strings.Contains(w.Body.String(), "content_blocked") {
				t.Fatal("refusal was not the submitted guardrail's verdict")
			}
		})
	}
}

func TestPlaygroundSingleProviderAttempt(t *testing.T) {
	configure := func(cfg *config.Config) {
		// The second target activates routed failover. Both base adapters go
		// to this fixture so an unintended fallback is counted as well.
		cfg.Providers["backup"] = cfg.Providers["openai"]
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"gpt-5.5": {{Provider: "openai", Weight: 1}, {Provider: "backup", Weight: 1}},
		}
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
		cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: time.Millisecond}
	}
	for _, code := range []int{http.StatusGatewayTimeout, http.StatusTemporaryRedirect} {
		t.Run(http.StatusText(code), func(t *testing.T) {
			f := newKeywordR2FixtureWith(t, configure, func(w http.ResponseWriter, r *http.Request) {
				if code == http.StatusTemporaryRedirect {
					w.Header().Set("Location", "/replayed")
				}
				w.WriteHeader(code)
			})
			w := playgroundPost(f.gateway.Config.Handler, playgroundBody("hello", ""), playgroundAdmin)
			if w.Code < 400 || w.Header().Get("X-Playground-Chat") != "1" || f.count() != 1 {
				t.Fatalf("status=%d provider calls=%d, want chat failure after one attempt", w.Code, f.count())
			}
			if code == http.StatusGatewayTimeout {
				// Positive control: the same route really does retry ordinarily.
				raw, release := f.server.keyStore.NewPlaygroundKey("keyword-org")
				defer release()
				status, _ := f.send(t, raw, "hello")
				if status < 400 || f.count() < 3 {
					t.Fatalf("ordinary chat status=%d attempts=%d, want retry", status, f.count()-1)
				}
			}
		})
	}
}
