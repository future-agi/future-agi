package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const backgroundOrgKey = "fixture-org-provider-key-0001"

// backgroundUpstream answers a background request "queued", and each poll with
// status. Other requests are answered at once.
type backgroundUpstream struct {
	*httptest.Server
	mu     sync.Mutex
	status string
	polls  []string // the credential of each poll
	posts  int
	onPoll func() // runs during each poll, when set
}

func newBackgroundUpstream(t *testing.T) *backgroundUpstream {
	t.Helper()
	u := &backgroundUpstream{status: "in_progress"}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		u.mu.Lock()
		onPoll := u.onPoll
		u.mu.Unlock()
		if onPoll != nil && strings.HasPrefix(r.URL.Path, "/v1/responses/") {
			onPoll()
		}
		u.mu.Lock()
		defer u.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		id, status, output := "resp_done", "completed", `[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"the answer"}]}]`
		if r.Method == http.MethodGet && !strings.HasPrefix(r.URL.Path, "/v1/responses/") {
			_, _ = io.WriteString(w, `{"data":[]}`) // a model list
			return
		}
		if r.Method == http.MethodGet {
			u.polls = append(u.polls, strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
			id, status = "resp_bg", u.status
		} else {
			u.posts++
			if body, _ := io.ReadAll(r.Body); strings.Contains(string(body), `"background":true`) {
				id, status = "resp_bg", "queued"
			}
		}
		if status != "completed" {
			output = "[]"
		}
		_, _ = io.WriteString(w, `{"id":"`+id+`","object":"response","status":"`+status+`","model":"gpt-4o","output":`+output+`}`)
	}))
	t.Cleanup(u.Close)
	return u
}

// finish ends the background response; during runs in each poll from then on.
func (u *backgroundUpstream) finish(during func()) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.status, u.onPoll = "completed", during
}

func (u *backgroundUpstream) counts() (polls []string, posts int) {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.polls...), u.posts
}

type backgroundReplicas struct {
	t        *testing.T
	upstream *backgroundUpstream
	a, b     *Server
	keys     map[*Server]string // a user's key of alpha on each gateway
	record   func(id string) map[string]string
	put      func(id string, fields ...any) // a record as an earlier version writes it
}

// newBackgroundReplicas runs two gateways on one Redis. The org alpha has its
// own provider key.
func newBackgroundReplicas(t *testing.T) *backgroundReplicas {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	g := &backgroundReplicas{t: t, upstream: newBackgroundUpstream(t), keys: map[*Server]string{}}
	g.a, _ = newSharedStoreReplica(t, g.upstream.URL, client, prefix)
	g.b, _ = newSharedStoreReplica(t, g.upstream.URL, client, prefix)
	for _, s := range []*Server{g.a, g.b} {
		_, g.keys[s] = s.keyStore.Create("app", "owner", nil, nil, map[string]string{"org_id": "alpha"})
	}
	g.setKey(backgroundOrgKey)
	g.put = func(id string, fields ...any) {
		now := time.Now()
		fields = append(fields, "org_id", "alpha", "created_ns", now.UnixNano(), "expires_ns", now.Add(time.Hour).UnixNano())
		if err := client.Redis().HSet(t.Context(), prefix+"responses:v1:{alpha:"+id+"}:resp", fields...).Err(); err != nil {
			t.Fatal(err)
		}
	}
	g.record = func(id string) map[string]string {
		keys, err := client.Redis().Keys(t.Context(), prefix+"*"+id+"}:resp").Result()
		if err != nil || len(keys) != 1 {
			t.Fatalf("records of %s: %v, err=%v", id, keys, err)
		}
		fields, err := client.Redis().HGetAll(t.Context(), keys[0]).Result()
		if err != nil {
			t.Fatal(err)
		}
		return fields
	}
	return g
}

func (g *backgroundReplicas) setKey(key string) {
	for _, s := range []*Server{g.a, g.b} {
		s.TenantStore.Set("alpha", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: key, Models: []string{"gpt-4o"}},
		}})
	}
}

// call returns the status, the error code and the response's own status.
func (g *backgroundReplicas) call(s *Server, method, path, token, body string) (int, string, string) {
	g.t.Helper()
	w := doReplicaHTTP(s, method, path, token, strings.NewReader(body), map[string]string{"Content-Type": "application/json"})
	var out struct {
		Status string `json:"status"`
		Error  struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		g.t.Fatalf("%s %s: %d %q", method, path, w.Code, w.Body.String())
	}
	return w.Code, out.Error.Code, out.Status
}

func (g *backgroundReplicas) want(what string, s *Server, method, path, body string, code int, errCode, status string) {
	g.t.Helper()
	gotCode, gotErr, gotStatus := g.call(s, method, path, g.keys[s], body)
	if gotCode != code || gotErr != errCode || gotStatus != status {
		g.t.Fatalf("%s: %d %q %q, want %d %q %q", what, gotCode, gotErr, gotStatus, code, errCode, status)
	}
}

const (
	backgroundRequest = `{"model":"gpt-4o","input":"hi","background":true}`
	storedRequest     = `{"model":"gpt-4o","input":"hi"}`
	backgroundPath    = "/v1/responses/resp_bg"
)

func TestBackgroundResponse_AnyReplicaReadsTheFinishedAnswer(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	for field, value := range g.record("resp_bg") {
		if strings.Contains(value, backgroundOrgKey) {
			t.Errorf("Redis field %s holds the provider key", field)
		}
	}
	g.want("GET on B while it runs", g.b, "GET", backgroundPath, "", 200, "", "in_progress")

	// Another org is told nothing, and its call does not reach the provider.
	if code, errCode, _ := g.call(g.b, "GET", backgroundPath, replicaForeignToken, ""); code != 404 || errCode != "response_not_found" {
		t.Fatalf("GET by another org: %d %s, want 404", code, errCode)
	}
	g.upstream.finish(nil)
	g.want("GET on B", g.b, "GET", backgroundPath, "", 200, "", "completed")
	g.want("GET on A", g.a, "GET", backgroundPath, "", 200, "", "completed")
	if polls, _ := g.upstream.counts(); strings.Join(polls, ",") != backgroundOrgKey+","+backgroundOrgKey {
		t.Fatalf("polls with %q, want two with the org's key", polls)
	}
}

// An org adds its own provider key after the gateway's made the response.
func TestBackgroundResponse_IsReadWithTheCredentialThatMadeIt(t *testing.T) {
	g := newBackgroundReplicas(t)
	for _, s := range []*Server{g.a, g.b} {
		s.TenantStore.Set("alpha", &tenant.OrgConfig{})
	}
	if code, errCode, _ := g.call(g.a, "POST", "/v1/responses", replicaOwnerToken, backgroundRequest); code != 200 {
		t.Fatalf("create on A: %d %s", code, errCode)
	}
	g.setKey(backgroundOrgKey)
	g.upstream.finish(nil)
	g.want("GET on B", g.b, "GET", backgroundPath, "", 200, "", "completed")
	if polls, _ := g.upstream.counts(); strings.Join(polls, ",") != "fixture-operator-provider" {
		t.Fatalf("polls with %q, want one with the gateway's key", polls)
	}
}

// The provider is asked only with the credential that made the response, also
// when the gateway has a provider of the same name.
func TestBackgroundResponse_ChangedProviderIsNotPolled(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	g.upstream.finish(nil)
	for change, apply := range map[string]func(){
		"another key": func() { g.setKey("fixture-org-provider-key-0002") },
		"no provider of its own": func() {
			for _, s := range []*Server{g.a, g.b} {
				s.TenantStore.Set("alpha", &tenant.OrgConfig{})
			}
		},
	} {
		apply()
		for _, s := range []*Server{g.a, g.b} {
			g.want("GET with "+change, s, "GET", backgroundPath, "", 409, "response_provider_changed", "")
		}
	}
	if polls, _ := g.upstream.counts(); len(polls) != 0 {
		t.Fatalf("the provider was asked with %q", polls)
	}
	g.setKey(backgroundOrgKey)
	g.want("GET on B with the first key again", g.b, "GET", backgroundPath, "", 200, "", "completed")
}

func TestBackgroundResponse_ReadsAtTheSameTimeAgree(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	var both sync.WaitGroup // each poll waits for the other
	both.Add(2)
	g.upstream.finish(func() { both.Done(); both.Wait() })
	statuses := make(chan string, 2)
	for _, s := range []*Server{g.a, g.b} {
		go func() {
			w := doReplicaHTTP(s, "GET", backgroundPath, g.keys[s], nil, nil)
			statuses <- w.Body.String()
		}()
	}
	for range 2 {
		if body := <-statuses; !strings.Contains(body, "the answer") {
			t.Errorf("one of two reads at the same time gave %s", body)
		}
	}
	g.want("a later GET", g.a, "GET", backgroundPath, "", 200, "", "completed")
	if polls, _ := g.upstream.counts(); len(polls) != 2 {
		t.Errorf("%d polls, want the two that ran together", len(polls))
	}
}

func TestBackgroundResponse_DeleteDuringAReadWins(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	g.upstream.finish(func() {
		if w := doReplicaHTTP(g.a, "DELETE", backgroundPath, g.keys[g.a], nil, nil); w.Code != 200 {
			t.Errorf("DELETE on A: %d %s", w.Code, w.Body.String())
		}
	})
	g.want("GET on B that was running", g.b, "GET", backgroundPath, "", 404, "response_not_found", "")
	g.want("GET on A", g.a, "GET", backgroundPath, "", 404, "response_not_found", "")
	if polls, _ := g.upstream.counts(); len(polls) != 1 {
		t.Errorf("%d polls, want 1", len(polls))
	}
}

// blockingOutputCheck is the guardrail plugin with a check that blocks.
type blockingOutputCheck struct{ responsesOutputRefusal }

func (blockingOutputCheck) Name() string { return "guardrails" }

func TestBackgroundResponse_AnswerReadOnAnotherReplicaIsChecked(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	g.upstream.finish(nil)
	unchecked := g.b.handlers.engine
	g.b.handlers.engine = pipeline.NewEngine(authplugin.New(g.b.keyStore, true), blockingOutputCheck{})
	g.want("GET on B with a check that blocks", g.b, "GET", backgroundPath, "", 403, "content_blocked", "")
	if fields := g.record("resp_bg"); fields["pending"] != "1" || strings.Contains(fields["body"], "the answer") {
		t.Fatalf("a refused answer was stored: %v", fields)
	}
	g.b.handlers.engine = unchecked
	g.want("GET on B without it", g.b, "GET", backgroundPath, "", 200, "", "completed")
}

// Records written before the gateway stored the provider and the fingerprint.
func TestStoredResponse_FromAnEarlierVersion(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.put("resp_done", "body", `{"id":"resp_done","object":"response","status":"completed"}`)
	g.put("resp_bg", "body", `{"id":"resp_bg","object":"response","status":"queued"}`)
	g.upstream.finish(nil)
	g.want("GET of a finished one", g.a, "GET", "/v1/responses/resp_done", "", 200, "", "completed")
	g.want("GET of a pending one", g.a, "GET", backgroundPath, "", 200, "", "queued")
	g.want("continue", g.a, "POST", "/v1/responses", `{"model":"gpt-4o","input":"more","previous_response_id":"resp_done"}`, 404, "response_not_found", "")
	if polls, posts := g.upstream.counts(); len(polls) != 0 || posts != 0 {
		t.Errorf("%d polls and %d requests, want none", len(polls), posts)
	}
}

func TestStoredResponse_ContinuesOnAnyReplicaUntilDeleted(t *testing.T) {
	g := newBackgroundReplicas(t)
	const next = `{"model":"gpt-4o","input":"more","previous_response_id":"resp_done"}`
	g.want("create on A", g.a, "POST", "/v1/responses", storedRequest, 200, "", "completed")
	g.want("continue on B", g.b, "POST", "/v1/responses", next, 200, "", "completed")

	// Redis does not answer: neither "not found" nor a call to the provider.
	shared := g.b.handlers.responsesStore
	g.b.handlers.responsesStore = responses.NewRedisStore(nil, "test:unavailable:", time.Hour)
	_, before := g.upstream.counts()
	g.want("continue without Redis", g.b, "POST", "/v1/responses", next, 503, "store_unavailable", "")
	if _, posts := g.upstream.counts(); posts != before {
		t.Fatal("a continuation that could not be checked reached the provider")
	}
	g.b.handlers.responsesStore = shared

	if code, _, _ := g.call(g.a, "DELETE", "/v1/responses/resp_done", g.keys[g.a], ""); code != 200 {
		t.Fatalf("DELETE on A: %d", code)
	}
	g.want("continue on A after the delete", g.a, "POST", "/v1/responses", next, 404, "response_not_found", "")
	g.want("continue on B after the delete", g.b, "POST", "/v1/responses", next, 404, "response_not_found", "")
}

// The gateway itself refuses a continuation of an unknown response (404) and
// one that Redis cannot confirm (503). Neither asks another target, counts
// against a target's health or opens its circuit.
func TestStoredResponse_RefusedContinuationIsNotAProviderFailure(t *testing.T) {
	for _, tc := range []struct {
		name, stream string
		store        *responses.Store
		status       int
	}{
		{"unknown", "false", responses.NewStore(time.Minute), http.StatusNotFound},
		{"unknown, stream", "true", responses.NewStore(time.Minute), http.StatusNotFound},
		{"outage", "false", responses.NewRedisStore(nil, "", time.Minute), http.StatusServiceUnavailable},
		{"outage, stream", "true", responses.NewRedisStore(nil, "", time.Minute), http.StatusServiceUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstream := newBackgroundUpstream(t)
			cfg := timeLimitConfig(&slowProvider{Server: upstream.Server})
			p := cfg.Providers["p"]
			p.APIKey = "fixture-provider-key-0001"
			cfg.Providers = map[string]config.ProviderConfig{"p": p, "q": p}
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": {{Provider: "p", Weight: 1}, {Provider: "q", Weight: 1}}}
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusNotFound, http.StatusServiceUnavailable}}
			cfg.Routing.CircuitBreaker.OnStatusCodes = cfg.Routing.Failover.OnStatusCodes
			srv, gateway := adaptiveServer(t, cfg)
			srv.handlers.responsesStore = tc.store
			for range timeLimitThreshold {
				if got := timeLimitSend(t, gateway, "/v1/responses", `{"model":"m","input":"hi","previous_response_id":"resp_done","stream":`+tc.stream+`}`, "", ""); got != tc.status {
					t.Fatalf("continue: %d, want %d", got, tc.status)
				}
			}
			for _, target := range []string{"p", "q"} {
				if health := srv.handlers.healthMonitor.GetHealth(target); health.RequestCount != 0 || health.ErrorCount != 0 {
					t.Errorf("%s: %d health samples, %d errors, want none", target, health.RequestCount, health.ErrorCount)
				}
			}
			if got := timeLimitSend(t, gateway, "/v1/responses", `{"model":"m","input":"hi"}`, "", ""); got != http.StatusOK {
				t.Errorf("the next request: %d, want 200", got)
			}
			if _, posts := upstream.counts(); posts != 1 {
				t.Errorf("the provider got %d requests, want 1", posts)
			}
		})
	}
}
