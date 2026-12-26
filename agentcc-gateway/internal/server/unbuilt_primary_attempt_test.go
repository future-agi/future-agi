package server

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A provider whose host does not resolve cannot be set up, so the model
// fallback is chosen before any attempt is made. The record names both, as it
// does for a provider that refuses the connection: the log said that the
// fallback was the first and only choice.
func TestFallbackNamesTheProviderThatCouldNotBeSetUp(t *testing.T) {
	// Keep the listener bound for the entire test so no concurrent test server
	// can claim the port; accepting and closing each TCP connection produces an
	// immediate upstream network error every time.
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	dropDone := make(chan struct{})
	go func() {
		defer close(dropDone)
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			_ = conn.Close()
		}
	}()
	t.Cleanup(func() {
		_ = ln.Close()
		<-dropDone
	})
	refusedURL := "http://" + ln.Addr().String()
	down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }))
	defer down.Close()
	spare := startAttemptUpstream(t, `{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}`, "")

	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"gone":    {Enabled: true, APIKey: "k", BaseURL: "https://no-such-host.invalid/v1", APIFormat: "openai", Models: []string{"gone-mini", "gone-alone", "gone-long", "gone-longer"}},
			"lost":    {Enabled: true, APIKey: "k", BaseURL: "https://another-host.invalid/v1", APIFormat: "openai", Models: []string{"lost-mini"}},
			"refuses": {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"refuses-mini", "refuses-long", "refuses-last"}},
			"down":    {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"down-mini"}},
			"spare":   {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"spare-mini"}},
		},
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks: map[string][]string{"gone-mini": {"spare-mini"}, "refuses-mini": {"spare-mini"},
				"gone-long": {"lost-mini", "spare-mini"}, "refuses-long": {"lost-mini", "spare-mini"}, "refuses-last": {"spare-none", "lost-mini"},
				"gone-longer": {"lost-mini", "refuses-mini", "spare-mini"}, "down-mini": {"lost-mini", "spare-mini"}},
		},
	})
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"refuses": {BaseURL: refusedURL + "/v1", APIFormat: "openai"},
		"down":    {BaseURL: down.URL + "/v1", APIFormat: "openai"},
		"spare":   {BaseURL: spare.URL + "/v1", APIFormat: "openai"},
	}, false)
	keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	key, raw := keys.Create("key", "owner", nil, nil, map[string]string{"org_id": "org"}, "off")
	key.KeyType = "byok"
	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatal(err)
	}
	// send returns the answer's status and the attempts the log is given. begun
	// is the first attempt as the checks before it saw it.
	var begun string
	breakers := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	send := func(t *testing.T, body string) (int, []models.Attempt) {
		t.Helper()
		capture := &attemptsCapture{}
		h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keys, true), capture), 1<<20, 5*time.Second, 10*time.Second,
			nil, nil, nil,
			routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), breakers),
			nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, store, cache, keys)
		begun = ""
		h.hookObserver = func(hook, detail string, _ *models.RequestContext) {
			if hook == hookBeginAttempt && begun == "" {
				begun = detail
			}
		}
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+raw)
		w := httptest.NewRecorder()
		h.ChatCompletion(w, req)
		// A stream's post step may still run when its last chunk is written.
		for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(5 * time.Millisecond) {
			capture.mu.Lock()
			runs := capture.runs
			capture.mu.Unlock()
			if runs > 0 {
				break
			}
		}
		attempts, _, _, _ := capture.last()
		return w.Code, attempts
	}

	for _, stream := range []string{"false", "true"} {
		for _, tc := range []struct {
			name, provider, extra string
			kind                  models.AttemptKind
		}{
			{"the org's chain", "gone", "", models.AttemptModelFallback},
			{"the caller's models[]", "gone", `,"models":["spare-mini"]`, models.AttemptRequestFallback},
			{"a refused connection", "refuses", "", models.AttemptModelFallback},
		} {
			t.Run(tc.name+" stream="+stream, func(t *testing.T) {
				model := tc.provider + "-mini"
				status, attempts := send(t, `{"model":"`+model+`","stream":`+stream+tc.extra+`,"messages":[{"role":"user","content":"hi"}]}`)
				if status != http.StatusOK || len(attempts) != 2 {
					t.Fatalf("status %d, attempts %+v; want the failed provider and the fallback", status, attempts)
				}
				first, hop := attempts[0], attempts[1]
				if first.Kind != models.AttemptPrimary || first.Provider != tc.provider || first.Model != model || first.Index != 1 ||
					first.Outcome != models.OutcomeError || first.ErrorClass != models.ErrClassNetwork || first.ErrorOrigin != models.OriginUpstream ||
					first.StatusCode != http.StatusBadGateway || first.CredentialType != models.CredentialBYOK || first.ErrorMessage == "" || first.Billable {
					t.Errorf("first attempt = %+v; want a network error of %s", first, tc.provider)
				}
				if tc.provider == "gone" && (!strings.Contains(first.ErrorMessage, `"gone"`) || !strings.Contains(first.ErrorMessage, "no-such-host.invalid")) {
					t.Errorf("message = %q; want the provider and its host", first.ErrorMessage)
				}
				if hop.Kind != tc.kind || hop.Reason != models.ReasonNetwork || hop.Provider != "spare" || hop.Outcome != models.OutcomeSuccess || hop.Index != 2 {
					t.Errorf("second attempt = %+v; want a %s that served", hop, tc.kind)
				}
				if want := "primary spare spare-mini"; tc.provider == "gone" && begun != want {
					t.Errorf("the checks before the first call saw %q, want %q", begun, want)
				}
				for i := range attempts { // no middleware here gives the request an id
					attempts[i].AttemptID = models.AttemptID("request", i+1)
					attempts[i].FinancialID = attempts[i].AttemptID
				}
				checkAttemptsMatchSchema(t, attempts)
			})
		}
	}

	// So does one of a fallback model in the middle of a chain, once, also when the
	// chain is gone through again after the provider it had chosen failed. Each entry is
	// the kind, the provider, the outcome and why the request came to it.
	for _, stream := range []string{"false", "true"} {
		for _, tc := range []struct{ name, model, extra, want string }{
			{"after one that could not be set up either", "gone-long", "", "primary gone error, model_fallback lost error network, model_fallback spare success network"},
			{"after a refused connection", "refuses-long", "", "primary refuses error, model_fallback lost error network, model_fallback spare success network"},
			{"after one that is down", "down-mini", "", "primary down error, model_fallback lost error status_5xx, model_fallback spare success network"},
			{"the caller's models[]", "gone-mini", `,"models":["lost-mini","spare-mini"]`, "primary gone error, request_fallback lost error network, request_fallback spare success network"},
			{"a chain that is gone through twice", "gone-longer", "", "primary gone error, model_fallback lost error network, model_fallback refuses error network, model_fallback refuses error network, model_fallback spare success network"},
			{"behind a model that nobody serves", "nobody-has-it", `,"models":["lost-mini","spare-mini"]`, "primary lost error, request_fallback spare success network"},
			{"with nothing after it, as before", "refuses-last", "", "primary refuses error"},
		} {
			t.Run("in the middle: "+tc.name+" stream="+stream, func(t *testing.T) {
				status, attempts := send(t, `{"model":"`+tc.model+`","stream":`+stream+tc.extra+`,"messages":[{"role":"user","content":"hi"}]}`)
				var got []string
				for i, a := range attempts {
					if i > 0 && a.StartedAt.Before(attempts[i-1].StartedAt) {
						t.Errorf("attempt %d started at %v, before the one ahead of it at %v", i+1, a.StartedAt, attempts[i-1].StartedAt)
					}
					got = append(got, strings.TrimSpace(string(a.Kind)+" "+a.Provider+" "+string(a.Outcome)+" "+a.Reason))
					if a.Index != i+1 || a.Provider == "lost" && (!a.NotSent || a.Billable || a.CredentialType != models.CredentialBYOK || !strings.Contains(a.ErrorMessage, `"lost"`) || !strings.Contains(a.ErrorMessage, "another-host.invalid")) {
						t.Errorf("attempt %d = %+v", i+1, a)
					}
					attempts[i].AttemptID = models.AttemptID("request", i+1)
					attempts[i].FinancialID = attempts[i].AttemptID
				}
				if strings.Join(got, ", ") != tc.want {
					t.Errorf("attempts\n%s\nwant\n%s", strings.Join(got, ", "), tc.want)
				}
				if served := strings.Contains(tc.want, "success"); served != (status == http.StatusOK) {
					t.Errorf("status %d", status)
				}
				checkAttemptsMatchSchema(t, attempts)
			})
		}
	}

	// A fallback whose circuit is open is no attempt. The providers before and after it are
	// named all the same.
	t.Run("in the middle: behind an open circuit", func(t *testing.T) {
		breakers = routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, SuccessThreshold: 1, Cooldown: time.Hour, GateDirectCalls: true}, nil)
		defer func() { breakers = routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil) }()
		for _, want := range []string{"gone down lost spare", "gone lost spare"} { // the first call opens it
			status, attempts := send(t, `{"model":"gone-mini","models":["down-mini","lost-mini","spare-mini"],"messages":[{"role":"user","content":"hi"}]}`)
			var got []string
			for _, a := range attempts {
				got = append(got, a.Provider)
			}
			if named := strings.Join(got, " "); status != http.StatusOK || named != want {
				t.Errorf("status %d, attempts at %s, want %s", status, named, want)
			}
			if attempts[0].Kind != models.AttemptPrimary || attempts[len(attempts)-1].Reason != models.ReasonNetwork {
				t.Errorf("attempts %+v", attempts)
			}
		}
	})

	// With nothing to take its place the answer names the provider, and no
	// call was made.
	if status, attempts := send(t, `{"model":"gone-alone","messages":[{"role":"user","content":"hi"}]}`); status != http.StatusBadGateway || len(attempts) != 0 {
		t.Errorf("without a fallback: status %d, attempts %+v; want 502 and none", status, attempts)
	}
}

// A provider of a fallback model that could not be set up is noted only for the chain
// that the record is of, and only when nothing else serves the model.
func TestAFallbackModelNotesAProviderThatCouldNotBeSetUpWhenNothingServesIt(t *testing.T) {
	org := map[string]*tenant.ProviderConfig{"lost": {Enabled: true, APIKey: "k", BaseURL: "https://another-host.invalid/v1", APIFormat: "openai", Models: []string{"lost-mini", "backup-model"}}}
	for _, tc := range []struct {
		name, keyType, model, lock string
		excluded                   map[string]bool
		served                     bool
		noted                      int
	}{
		{"nothing serves it", "byok", "lost-mini", "", nil, false, 1},
		{"the gateway's own provider serves it", "internal", "backup-model", "", nil, true, 0},
		{"after another provider was refused", "internal", "lost-mini", "", map[string]bool{"b": true}, false, 1},
		{"a request that is held to that provider", "byok", "lost-mini", "lost", nil, false, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness lockedFallbackWitness
			srv, _ := orgOnlyLockGateway(t, &witness, org, func(cfg *config.Config) {
				p := cfg.Providers["a"]
				p.Models = append(p.Models, "backup-model")
				cfg.Providers["a"] = p
			})
			newRC := func() *models.RequestContext {
				rc := orgOnlyLockedRC(tc.keyType)
				delete(rc.Metadata, "provider_locked")
				delete(rc.Metadata, "provider_lock_target")
				rc.ProviderLocked, rc.LockedProvider = tc.lock != "", tc.lock
				return rc
			}
			cfg := srv.handlers.tenantStore.Get("synthetic-org")
			rc := newRC()
			_, _, _, _, ok := srv.handlers.resolveFallbackProviderWithExclusion(context.Background(), "synthetic-org", cfg, rc, tc.model, tc.excluded)
			if ok != tc.served || len(rc.UnbuiltHops) != tc.noted {
				t.Errorf("served %v, noted %+v; want %v and %d", ok, rc.UnbuiltHops, tc.served, tc.noted)
			}
			if tc.noted == 1 && len(rc.UnbuiltHops) == 1 && (rc.UnbuiltHops[0].Provider != "lost" || rc.UnbuiltHops[0].Model != tc.model) {
				t.Errorf("noted %+v", rc.UnbuiltHops[0])
			}
			rc = newRC()
			srv.handlers.resolveFallbackProviderExcluding(context.Background(), "synthetic-org", cfg, rc, tc.model, tc.excluded)
			if len(rc.UnbuiltHops) != 0 {
				t.Errorf("noted for a choice that is no chain: %+v", rc.UnbuiltHops[0])
			}
		})
	}
}

// Before an attempt that is skipped, such a provider has the reason of the failure before
// it, and one without a reason of its own leaves that to the next.
func TestAProviderThatCouldNotBeSetUpKeepsTheReasonOfTheMove(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	(&Handlers{}).recordSkippedHop(rc, models.AttemptPrimary, models.ReasonPolicy, "p", "m")
	rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "down", Model: "m", Outcome: models.OutcomeError, ErrorClass: models.ErrClassUpstream5xx})
	rc.UnbuiltHops = []*models.UnbuiltProvider{{Provider: "blocked", Model: "m", Class: models.ErrClassUnknown, Origin: models.OriginGateway}, {Provider: "lost", Model: "m", Class: models.ErrClassNetwork, Reason: models.ReasonNetwork}}
	(&Handlers{}).recordSkippedHop(rc, models.AttemptModelFallback, models.ReasonSkippedBudget, "dear", "m")
	var got []string
	for _, a := range rc.AttemptsSnapshot() {
		got = append(got, a.Provider+":"+a.Reason)
	}
	if want := "p:policy down: blocked:status_5xx lost:status_5xx dear:skipped_budget"; strings.Join(got, " ") != want {
		t.Errorf("got %s, want %s", strings.Join(got, " "), want)
	}
	if sentAttempt(rc) != true {
		t.Error("the call to down was sent")
	}
	other := models.AcquireRequestContext()
	defer other.Release()
	other.AddAttempt(models.Attempt{Provider: "lost", Outcome: models.OutcomeError, NotSent: true})
	if sentAttempt(other) {
		t.Error("a provider that could not be set up was not sent anything")
	}
}
