package server

import (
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
	spare := startAttemptUpstream(t, `{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}`, "")

	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"gone":    {Enabled: true, APIKey: "k", BaseURL: "https://no-such-host.invalid/v1", APIFormat: "openai", Models: []string{"gone-mini", "gone-alone"}},
			"refuses": {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"refuses-mini"}},
			"spare":   {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"spare-mini"}},
		},
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"gone-mini": {"spare-mini"}, "refuses-mini": {"spare-mini"}},
		},
	})
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"refuses": {BaseURL: refusedURL + "/v1", APIFormat: "openai"},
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
	send := func(t *testing.T, body string) (int, []models.Attempt) {
		t.Helper()
		capture := &attemptsCapture{}
		h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keys, true), capture), 1<<20, 5*time.Second, 10*time.Second,
			nil, nil, nil,
			routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)),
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

	// With nothing to take its place the answer names the provider, and no
	// call was made.
	if status, attempts := send(t, `{"model":"gone-alone","messages":[{"role":"user","content":"hi"}]}`); status != http.StatusBadGateway || len(attempts) != 0 {
		t.Errorf("without a fallback: status %d, attempts %+v; want 502 and none", status, attempts)
	}
}
