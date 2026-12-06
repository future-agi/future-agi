package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	asyncjobs "github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Synthetic keys: four byok keys of one org, one limited to provider a, one
// limited to provider b, one limited to provider c (neither routing target)
// and one with no provider list, and an internal key limited to a.
const (
	keyACLRestricted   = "synthetic-acl-restricted"
	keyACLOnlyB        = "synthetic-acl-only-b"
	keyACLNeither      = "synthetic-acl-neither"
	keyACLUnrestricted = "synthetic-acl-open"
	keyACLInternal     = "synthetic-acl-internal"
)

// keyACLUpstream records every POST it receives, whatever the path, so that a
// refused request is seen to reach no upstream at all. It serves chat
// completions (plain and streamed) and legacy completions.
func keyACLUpstream(t *testing.T, id string, witness *lockedFallbackWitness) *httptest.Server {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		witness.mu.Lock()
		witness.calls = append(witness.calls, id+":"+r.URL.Path+":"+req.Model)
		witness.mu.Unlock()
		switch {
		case r.URL.Path == "/v1/completions":
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"synthetic","object":"text_completion","model":%q,"choices":[{"text":"synthetic served","index":0,"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, req.Model)
		case r.URL.Path == "/v1/chat/completions" && req.Stream:
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"id\":\"synthetic\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"synthetic served\"}}]}\n\ndata: [DONE]\n\n", req.Model)
		case r.URL.Path == "/v1/chat/completions":
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"synthetic","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"synthetic served"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, req.Model)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(s.Close)
	return s
}

// keyACLGateway configures providers a and b, both for the operator and with
// the org's own credentials, so the rule limiting byok keys to their org's
// providers never decides a case here: only the key's provider list does.
//
// Models: model-a is on a and model-b on b. routed-model is on both, with
// routing targets b then a and failover enabled. b-fallback-a is on b with a
// model fallback to model-a; b-fallback-b is on b with a fallback to model-b.
// shared-model is on both with no routing targets, so the org's first provider
// by ID, a, serves it; a-fallback-shared is on a with a fallback to it.
func keyACLGateway(t *testing.T, witness *lockedFallbackWitness, configure func(*config.Config)) (*Server, *httptest.Server) {
	t.Helper()
	operatorA := keyACLUpstream(t, "operator-a", witness)
	operatorB := keyACLUpstream(t, "operator-b", witness)
	orgA := keyACLUpstream(t, "org-a", witness)
	orgB := keyACLUpstream(t, "org-b", witness)
	orgModelsA := []string{"model-a", "routed-model", "shared-model", "a-fallback-shared"}
	orgModelsB := []string{"model-b", "routed-model", "b-fallback-a", "b-fallback-b", "shared-model"}

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"a": {BaseURL: operatorA.URL, APIFormat: "openai", APIKey: "synthetic-operator-a", Models: []string{"model-a"}},
		"b": {BaseURL: operatorB.URL, APIFormat: "openai", APIKey: "synthetic-operator-b", Models: []string{"model-b"}},
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "synthetic-restricted", Key: keyACLRestricted, KeyType: "byok", Providers: []string{"a"}, Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-only-b", Key: keyACLOnlyB, KeyType: "byok", Providers: []string{"b"}, Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-neither", Key: keyACLNeither, KeyType: "byok", Providers: []string{"c"}, Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-open", Key: keyACLUnrestricted, KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-internal", Key: keyACLInternal, KeyType: "internal", Providers: []string{"a"}},
	}
	// One failover attempt: a target skipped for the key's list must not spend it.
	cfg.Routing = config.RoutingConfig{
		DefaultStrategy: "least-latency",
		Targets:         map[string][]config.RoutingTargetConfig{"routed-model": {{Provider: "b"}, {Provider: "a"}}},
		ModelFallbacks:  map[string][]string{"b-fallback-a": {"model-a"}, "b-fallback-b": {"model-b"}, "a-fallback-shared": {"shared-model"}},
		Failover:        config.FailoverConfig{Enabled: true, MaxAttempts: 1},
	}
	if configure != nil {
		configure(cfg)
	}
	orgCfg := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"a": {Enabled: true, APIKey: "synthetic-org-a", Models: orgModelsA},
		"b": {Enabled: true, APIKey: "synthetic-org-b", Models: orgModelsB},
	}}
	srv, gateway := lockedFallbackServer(t, cfg, orgCfg, map[string]config.ProviderConfig{
		"a": {BaseURL: orgA.URL, APIFormat: "openai", Models: orgModelsA},
		"b": {BaseURL: orgB.URL, APIFormat: "openai", Models: orgModelsB},
	})
	// b is the preferred routing target whenever both compete.
	if router := srv.handlers.registry.Router(); router != nil {
		router.RecordLatency("a", 2*time.Millisecond)
		router.RecordLatency("b", time.Millisecond)
	}
	return srv, gateway
}

func keyACLCompletion(t *testing.T, gateway *httptest.Server, model, key string, stream bool) (int, string, http.Header) {
	t.Helper()
	body, err := json.Marshal(map[string]any{"model": model, "prompt": "synthetic probe", "stream": stream})
	if err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/completions", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	client := gateway.Client()
	client.Timeout = 5 * time.Second
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, string(data), resp.Header
}

// expectKeyACLRefusal checks a refusal for the key's provider list: a JSON 403
// naming provider, sent before any stream starts and before any upstream call.
func expectKeyACLRefusal(t *testing.T, status int, body string, headers http.Header, calls []string, provider string) {
	t.Helper()
	if status != http.StatusForbidden || !strings.Contains(body, "permission_denied") || !strings.Contains(body, "does not have access to provider: "+provider) {
		t.Fatalf("want the key's provider refusal: status=%d body=%s", status, body)
	}
	if ct := headers.Get("Content-Type"); !strings.Contains(ct, "application/json") || strings.Contains(body, "data:") {
		t.Fatalf("refusal is not a JSON error: content-type=%q body=%s", ct, body)
	}
	if len(calls) != 0 {
		t.Fatalf("refused request reached an upstream: %q", calls)
	}
}

func expectKeyACLServed(t *testing.T, status int, body string, headers http.Header, calls []string, provider string, want ...string) {
	t.Helper()
	if status != http.StatusOK || !strings.Contains(body, "synthetic served") {
		t.Fatalf("want served: status=%d calls=%q body=%s", status, calls, body)
	}
	if got := headers.Get("x-agentcc-provider"); got != provider {
		t.Errorf("x-agentcc-provider=%q want %q", got, provider)
	}
	if fmt.Sprint(calls) != fmt.Sprint(want) {
		t.Errorf("calls=%q want=%q", calls, want)
	}
}

// A key limited to provider a is refused provider b on chat completions,
// plain and streamed, while the same model is served to a key with no list.
func TestKeyAllowedProvidersChat(t *testing.T) {
	chat := "/v1/chat/completions:"
	cases := []struct {
		name     string
		key      string
		model    string
		refused  bool
		provider string
		want     []string
	}{
		{name: "restricted/other-provider", key: keyACLRestricted, model: "model-b", refused: true},
		{name: "unrestricted/other-provider", key: keyACLUnrestricted, model: "model-b", provider: "b", want: []string{"org-b:" + chat + "model-b"}},
		{name: "restricted/allowed-provider", key: keyACLRestricted, model: "model-a", provider: "a", want: []string{"org-a:" + chat + "model-a"}},
		// Internal keys keep their current behaviour: the list is not applied.
		{name: "internal/other-provider", key: keyACLInternal, model: "model-b", provider: "b", want: []string{"operator-b:" + chat + "model-b"}},
		// A model fallback on a provider the key may use is served.
		{name: "restricted/fallback-to-allowed", key: keyACLRestricted, model: "b-fallback-a", provider: "a", want: []string{"org-a:" + chat + "model-a"}},
		// With no allowed candidate the key's refusal is returned.
		{name: "restricted/fallback-to-other", key: keyACLRestricted, model: "b-fallback-b", refused: true},
		// Failover skips a target outside the list without spending an attempt.
		{name: "restricted/failover-skips-other", key: keyACLRestricted, model: "routed-model", provider: "a", want: []string{"org-a:" + chat + "routed-model"}},
		{name: "unrestricted/failover-prefers-b", key: keyACLUnrestricted, model: "routed-model", provider: "b", want: []string{"org-b:" + chat + "routed-model"}},
	}
	for _, stream := range []bool{false, true} {
		for _, tc := range cases {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, tc.name), func(t *testing.T) {
				var witness lockedFallbackWitness
				_, gateway := keyACLGateway(t, &witness, nil)
				status, body, headers := adaptiveHTTPResponse(t, gateway, tc.model, tc.key, stream)
				calls := witness.snapshot()
				if tc.refused {
					expectKeyACLRefusal(t, status, body, headers, calls, "b")
					return
				}
				expectKeyACLServed(t, status, body, headers, calls, tc.provider, tc.want...)
				if stream && !strings.Contains(body, "[DONE]") {
					t.Errorf("stream not completed: %s", body)
				}
			})
		}
	}
}

// When the org's first provider for a model is outside the key's list but
// another of its providers serves the model, that provider is chosen, on the
// direct path and for a model fallback.
func TestKeyAllowedProvidersPrefersAllowedProvider(t *testing.T) {
	chat := "/v1/chat/completions:"
	cases := []struct {
		name     string
		key      string
		model    string
		provider string
		want     []string
	}{
		{name: "only-b/shared", key: keyACLOnlyB, model: "shared-model", provider: "b", want: []string{"org-b:" + chat + "shared-model"}},
		{name: "only-b/fallback-to-shared", key: keyACLOnlyB, model: "a-fallback-shared", provider: "b", want: []string{"org-b:" + chat + "shared-model"}},
		// Keys whose list includes a, or that have none, keep the first provider.
		{name: "restricted/shared", key: keyACLRestricted, model: "shared-model", provider: "a", want: []string{"org-a:" + chat + "shared-model"}},
		{name: "unrestricted/shared", key: keyACLUnrestricted, model: "shared-model", provider: "a", want: []string{"org-a:" + chat + "shared-model"}},
	}
	for _, stream := range []bool{false, true} {
		for _, tc := range cases {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, tc.name), func(t *testing.T) {
				var witness lockedFallbackWitness
				_, gateway := keyACLGateway(t, &witness, nil)
				status, body, headers := adaptiveHTTPResponse(t, gateway, tc.model, tc.key, stream)
				expectKeyACLServed(t, status, body, headers, witness.snapshot(), tc.provider, tc.want...)
				if stream && !strings.Contains(body, "[DONE]") {
					t.Errorf("stream not completed: %s", body)
				}
			})
		}
	}
}

// keyACLAsyncJob reads the job a queued request was accepted as and waits for
// the worker to finish it.
func keyACLAsyncJob(t *testing.T, srv *Server, status int, body string) *asyncjobs.Job {
	t.Helper()
	if status != http.StatusAccepted {
		t.Fatalf("job not queued: status=%d body=%s", status, body)
	}
	var queued struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal([]byte(body), &queued); err != nil || queued.JobID == "" {
		t.Fatalf("queued response: %s (%v)", body, err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		job := srv.handlers.asyncStore.Get(queued.JobID)
		if job == nil {
			t.Fatalf("job %s not found", queued.JobID)
		}
		if job.Status == asyncjobs.StatusCompleted || job.Status == asyncjobs.StatusFailed {
			return job
		}
		if time.Now().After(deadline) {
			t.Fatalf("job %s still %s", queued.JobID, job.Status)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// A queued chat job applies the key's provider list when the worker runs it:
// a job for a provider outside the list fails with the key's refusal and
// reaches no upstream, and a job the list allows is served, by an allowed
// provider when the org's first provider for the model is not.
func TestKeyAllowedProvidersAsync(t *testing.T) {
	chat := "/v1/chat/completions:"
	var witness lockedFallbackWitness
	srv, gateway := keyACLGateway(t, &witness, nil)
	queue := http.Header{}
	queue.Set("x-agentcc-async", "true")

	status, body, _ := adaptiveHTTPResponse(t, gateway, "model-b", keyACLRestricted, false, queue)
	job := keyACLAsyncJob(t, srv, status, body)
	if job.Status != asyncjobs.StatusFailed || job.Error == nil || job.Error.Status != http.StatusForbidden ||
		!strings.Contains(job.Error.Message, "does not have access to provider: b") {
		t.Fatalf("want the key's provider refusal: status=%s error=%+v", job.Status, job.Error)
	}
	if calls := witness.snapshot(); len(calls) != 0 {
		t.Fatalf("refused job reached an upstream: %q", calls)
	}

	status, body, _ = adaptiveHTTPResponse(t, gateway, "model-a", keyACLRestricted, false, queue)
	job = keyACLAsyncJob(t, srv, status, body)
	if job.Status != asyncjobs.StatusCompleted || job.Response == nil {
		t.Fatalf("allowed job not served: status=%s error=%+v", job.Status, job.Error)
	}
	if want := []string{"org-a:" + chat + "model-a"}; fmt.Sprint(witness.snapshot()) != fmt.Sprint(want) {
		t.Fatalf("allowed job: calls=%q want=%q", witness.snapshot(), want)
	}

	status, body, _ = adaptiveHTTPResponse(t, gateway, "shared-model", keyACLOnlyB, false, queue)
	job = keyACLAsyncJob(t, srv, status, body)
	if job.Status != asyncjobs.StatusCompleted || job.Response == nil {
		t.Fatalf("shared-model job not served: status=%s error=%+v", job.Status, job.Error)
	}
	if want := []string{"org-a:" + chat + "model-a", "org-b:" + chat + "shared-model"}; fmt.Sprint(witness.snapshot()) != fmt.Sprint(want) {
		t.Fatalf("shared-model job: calls=%q want=%q", witness.snapshot(), want)
	}
}

// When every routing target is outside the key's list, failover ends with the
// key's refusal and no upstream is called. Targets are tried b then a, so the
// refusal names a, the last one excluded.
func TestKeyAllowedProvidersFailoverExhausted(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var witness lockedFallbackWitness
			_, gateway := keyACLGateway(t, &witness, nil)
			status, body, headers := adaptiveHTTPResponse(t, gateway, "routed-model", keyACLNeither, stream)
			expectKeyACLRefusal(t, status, body, headers, witness.snapshot(), "a")

			// The same route serves a key with no list.
			status, body, headers = adaptiveHTTPResponse(t, gateway, "routed-model", keyACLUnrestricted, stream)
			expectKeyACLServed(t, status, body, headers, witness.snapshot(), "b", "org-b:/v1/chat/completions:routed-model")
		})
	}
}

// Legacy completions apply the list on the native path (openai-format
// providers, not streamed) and on the streamed path.
func TestKeyAllowedProvidersCompletions(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			path := ":/v1/completions:"
			if stream {
				path = ":/v1/chat/completions:"
			}
			var witness lockedFallbackWitness
			_, gateway := keyACLGateway(t, &witness, nil)
			status, body, headers := keyACLCompletion(t, gateway, "model-b", keyACLRestricted, stream)
			expectKeyACLRefusal(t, status, body, headers, witness.snapshot(), "b")

			status, body, _ = keyACLCompletion(t, gateway, "model-b", keyACLUnrestricted, stream)
			calls := witness.snapshot()
			if status != http.StatusOK || !strings.Contains(body, "synthetic served") {
				t.Fatalf("unrestricted key not served: status=%d calls=%q body=%s", status, calls, body)
			}
			if want := []string{"org-b" + path + "model-b"}; fmt.Sprint(calls) != fmt.Sprint(want) {
				t.Fatalf("unrestricted key: calls=%q want=%q", calls, want)
			}

			status, body, _ = keyACLCompletion(t, gateway, "model-a", keyACLRestricted, stream)
			calls = witness.snapshot()
			if status != http.StatusOK || !strings.Contains(body, "synthetic served") {
				t.Fatalf("restricted key on its provider not served: status=%d calls=%q body=%s", status, calls, body)
			}
			if want := []string{"org-b" + path + "model-b", "org-a" + path + "model-a"}; fmt.Sprint(calls) != fmt.Sprint(want) {
				t.Fatalf("restricted key on its provider: calls=%q want=%q", calls, want)
			}
		})
	}
}

// Admission refuses a provider outside the key's list before taking a breaker
// lease, as a local refusal that still carries the key's 403.
func TestKeyAllowedProvidersAdmission(t *testing.T) {
	var witness lockedFallbackWitness
	srv, _ := keyACLGateway(t, &witness, nil)
	p, ok := srv.handlers.registry.GetProvider("b")
	if !ok {
		t.Fatal("provider b not configured")
	}
	registry := srv.handlers.healthMonitor.CircuitBreakerRegistry()

	rc := &models.RequestContext{Provider: "b", Metadata: map[string]string{"auth_allowed_providers": "a"}}
	lease, err := srv.handlers.admitProvider(context.Background(), registry, rc, "b", p)
	defer lease.Abandon()
	var apiErr *models.APIError
	if !routing.IsAdmissionRefusal(err) || !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
		t.Fatalf("want a local 403 refusal, got %v", err)
	}
	if err := checkDecisionProviderACL(rc); err == nil {
		t.Fatal("decision check allowed a provider outside the list")
	}

	for name, metadata := range map[string]map[string]string{
		"listed":   {"auth_allowed_providers": "a,b"},
		"no-list":  {"key_type": "byok"},
		"internal": {"auth_allowed_providers": "a", "key_type": "internal"},
	} {
		rc := &models.RequestContext{Provider: "b", Metadata: metadata}
		lease, err := srv.handlers.admitProvider(context.Background(), registry, rc, "b", p)
		lease.Abandon()
		if err != nil {
			t.Errorf("%s: admission refused: %v", name, err)
		}
		if err := checkDecisionProviderACL(rc); err != nil {
			t.Errorf("%s: decision check refused: %v", name, err)
		}
	}
	if calls := witness.snapshot(); len(calls) != 0 {
		t.Fatalf("admission reached an upstream: %q", calls)
	}
}
