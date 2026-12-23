package server

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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
	keys     map[*Server]string               // a user's key of alpha on each gateway
	replica  func(upstreamURL string) *Server // another gateway on the same Redis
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
	g.replica = func(upstreamURL string) *Server {
		s, _ := newSharedStoreReplica(t, upstreamURL, client, prefix)
		_, g.keys[s] = s.keyStore.Create("app", "owner", nil, nil, map[string]string{"org_id": "alpha"})
		s.TenantStore.Set("alpha", ownProvider(backgroundOrgKey, nil))
		return s
	}
	g.a, g.b = g.replica(g.upstream.URL), g.replica(g.upstream.URL)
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

// ownProvider is alpha's config with its own key for the provider openai.
func ownProvider(key string, headers map[string]string) *tenant.OrgConfig {
	return &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: key, Models: []string{"gpt-4o"}, Headers: headers},
	}}
}

func (g *backgroundReplicas) setOrg(cfg *tenant.OrgConfig) {
	for _, s := range []*Server{g.a, g.b} {
		s.TenantStore.Set("alpha", cfg)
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
	g.setOrg(ownProvider(backgroundOrgKey, nil))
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
	for change, cfg := range map[string]*tenant.OrgConfig{
		"another key":            ownProvider("fixture-org-provider-key-0002", nil),
		"another header":         ownProvider(backgroundOrgKey, map[string]string{"X-Fixture-Project": "two"}),
		"no provider of its own": {},
	} {
		g.setOrg(cfg)
		for _, s := range []*Server{g.a, g.b} {
			g.want("GET with "+change, s, "GET", backgroundPath, "", 409, "response_provider_changed", "")
		}
	}
	other := newBackgroundUpstream(t)
	g.want("GET with another URL", g.replica(other.URL), "GET", backgroundPath, "", 409, "response_provider_changed", "")
	if polls, _ := other.counts(); len(polls) != 0 {
		t.Fatalf("another host was asked with %q", polls)
	}
	if polls, _ := g.upstream.counts(); len(polls) != 0 {
		t.Fatalf("the provider was asked with %q", polls)
	}
	g.setOrg(ownProvider(backgroundOrgKey, nil))
	g.want("GET on B with the first key again", g.b, "GET", backgroundPath, "", 200, "", "completed")
}

func TestBackgroundResponse_ReadsAtTheSameTimeAgree(t *testing.T) {
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	var polls atomic.Int32
	both := make(chan struct{})
	g.upstream.finish(func() {
		if polls.Add(1) == 2 {
			close(both)
		}
		select {
		case <-both:
		case <-time.After(5 * time.Second):
			t.Error("the other read did not ask the provider")
		}
	})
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
	if n := polls.Load(); n != 2 {
		t.Errorf("%d polls, want the two that ran together", n)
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

// streamUpstream answers a streamed request with events, and any other at once.
// It holds what follows the first two events until release is closed.
type streamUpstream struct {
	*httptest.Server
	release chan struct{}
	posts   atomic.Int32
}

func newStreamUpstream(t *testing.T, id, last string) *streamUpstream {
	t.Helper()
	u := &streamUpstream{release: make(chan struct{})}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = io.WriteString(w, `{"data":[]}`)
			return
		}
		u.posts.Add(1)
		answer := func(status string) string {
			return `{"id":"` + id + `","object":"response","status":"` + status + `","model":"m","output":[]}`
		}
		if body, _ := io.ReadAll(r.Body); !strings.Contains(string(body), `"stream":true`) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, answer("completed"))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, event := range []string{"created", "in_progress", last} {
			if event == last {
				select {
				case <-u.release:
				case <-r.Context().Done():
					return
				}
			}
			_, _ = io.WriteString(w, "event: response."+event+"\ndata: {\"type\":\"response."+event+"\",\"response\":"+answer(event)+"}\n\n")
			w.(http.Flusher).Flush()
		}
	}))
	t.Cleanup(u.Close)
	return u
}

// streamGateway is a gateway with a target for each upstream, the first one
// first, that fails over on a 404 and a 503.
func streamGateway(t *testing.T, store *responses.Store, upstreams ...*streamUpstream) (*Server, *httptest.Server) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{}
	cfg.Routing.DefaultStrategy = "weighted"
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{}
	weight := 1000000
	for i, u := range upstreams {
		name := string(rune('p' + i))
		cfg.Providers[name] = config.ProviderConfig{BaseURL: u.URL, APIFormat: "openai", APIKey: "fixture-provider-key-" + name, Models: []string{"m"}}
		cfg.Routing.Targets["m"] = append(cfg.Routing.Targets["m"], config.RoutingTargetConfig{Provider: name, Weight: weight})
		weight = 1
	}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusNotFound, http.StatusServiceUnavailable}}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, FailureThreshold: timeLimitThreshold, Cooldown: time.Hour}
	srv, gateway := adaptiveServer(t, cfg)
	srv.handlers.responsesStore = store
	return srv, gateway
}

func continueRequest(id, stream string) string {
	return `{"model":"m","input":"hi","previous_response_id":"` + id + `","stream":` + stream + `}`
}

// A continuation that Redis cannot confirm is refused with a 503 of the
// gateway: it asks no other target, and does not count against their health or
// open their circuits.
func TestStoredResponse_StoreOutageIsNotAProviderFailure(t *testing.T) {
	for _, stream := range []string{"false", "true"} {
		t.Run("stream="+stream, func(t *testing.T) {
			upstream := newStreamUpstream(t, "resp_s", "completed")
			srv, gateway := streamGateway(t, responses.NewRedisStore(nil, "", time.Minute), upstream, upstream) // each store call fails
			for range timeLimitThreshold {
				if got := timeLimitSend(t, gateway, "/v1/responses", continueRequest("resp_s", stream), "", ""); got != http.StatusServiceUnavailable {
					t.Fatalf("continue: %d, want 503", got)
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
			if posts := upstream.posts.Load(); posts != 1 {
				t.Errorf("the provider got %d requests, want 1", posts)
			}
		})
	}
}

// With 404 in the failover codes, a continuation goes on to the target that
// made the response.
func TestStoredResponse_ContinuesOnTheTargetThatMadeIt(t *testing.T) {
	for _, stream := range []string{"false", "true"} {
		t.Run("stream="+stream, func(t *testing.T) {
			first, maker := newStreamUpstream(t, "resp_p", "completed"), newStreamUpstream(t, "resp_q", "completed")
			close(maker.release)
			store := responses.NewStore(time.Minute)
			srv, gateway := streamGateway(t, store, first, maker)
			q, ok := srv.handlers.registry.GetProvider("q")
			if !ok {
				t.Fatal("no provider q")
			}
			store.PutBound("resp_made", "", q.(providers.ResponsesBindingProvider).ResponsesBinding(t.Context()), []byte(`{"id":"resp_made"}`))
			if got := timeLimitSend(t, gateway, "/v1/responses", continueRequest("resp_made", stream), "", ""); got != http.StatusOK {
				t.Errorf("continue: %d, want 200", got)
			}
			if got := timeLimitSend(t, gateway, "/v1/responses", continueRequest("resp_unknown", stream), "", ""); got != http.StatusNotFound {
				t.Errorf("continue an unknown response: %d, want 404", got)
			}
			if p, q := first.posts.Load(), maker.posts.Load(); p != 0 || q != 1 {
				t.Errorf("the targets got %d and %d requests, want 0 and 1", p, q)
			}
		})
	}
}

// openStream sends a streamed request and reads it up to the given event.
func openStream(t *testing.T, gateway *httptest.Server, until string) (rest *bufio.Reader, leave func()) {
	t.Helper()
	resp, err := gateway.Client().Post(gateway.URL+"/v1/responses", "application/json", strings.NewReader(`{"model":"m","input":"hi","stream":true}`))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resp.Body.Close() })
	rest = bufio.NewReader(resp.Body)
	for {
		line, err := rest.ReadString('\n')
		if err != nil {
			t.Fatalf("no event %s: %v", until, err)
		}
		if line == "event: "+until+"\n" {
			return rest, func() { resp.Body.Close() }
		}
	}
}

// A stream without a final answer that is stored can be continued, and not
// read: it ended incomplete, or its caller left it.
func TestStoredResponse_UnfinishedStreamCanBeContinued(t *testing.T) {
	stores := map[string]func(t *testing.T) *responses.Store{
		"memory": func(*testing.T) *responses.Store { return responses.NewStore(time.Minute) },
		"redis": func(t *testing.T) *responses.Store {
			addr := os.Getenv("TEST_REDIS_ADDR")
			if addr == "" {
				t.Skip("TEST_REDIS_ADDR not set")
			}
			client, prefix := batchtest.RedisNamespace(t, addr)
			return responses.NewRedisStore(client, prefix, time.Minute)
		},
	}
	for name, store := range stores {
		for _, end := range []string{"incomplete", "caller left"} {
			t.Run(name+"/"+end, func(t *testing.T) {
				upstream := newStreamUpstream(t, "resp_s", "incomplete")
				_, gateway := streamGateway(t, store(t), upstream)
				rest, leave := openStream(t, gateway, "response.in_progress")
				if end == "caller left" {
					leave()
				} else {
					close(upstream.release)
					_, _ = io.Copy(io.Discard, rest)
				}
				var got int
				for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
					if got = timeLimitSend(t, gateway, "/v1/responses", continueRequest("resp_s", "false"), "", ""); got == http.StatusOK {
						break
					}
				}
				if got != http.StatusOK {
					t.Errorf("continue: %d, want 200", got)
				}
			})
		}
	}
}

// stallingRedis forwards to the Redis at addr until stalled is set. From then
// on it accepts connections and data, and answers nothing.
func stallingRedis(t *testing.T, addr string) (string, *atomic.Bool) {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.Close() })
	stalled := &atomic.Bool{}
	go func() {
		for {
			conn, err := l.Accept()
			if err != nil {
				return
			}
			redis, err := net.Dial("tcp", addr)
			if err != nil {
				conn.Close()
				return
			}
			go func() { _, _ = io.Copy(conn, redis) }()
			go func() {
				defer conn.Close()
				defer redis.Close()
				buf := make([]byte, 64<<10)
				for {
					n, err := conn.Read(buf)
					if err != nil {
						return
					}
					if !stalled.Load() {
						_, _ = redis.Write(buf[:n])
					}
				}
			}()
		}
	}()
	return l.Addr().String(), stalled
}

func TestStoredResponse_StreamDoesNotWaitForRedis(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	for name, connect := range map[string]func(redisstate.Config) (*redisstate.Client, error){
		"client": redisstate.NewClient,
		"resilient client": func(cfg redisstate.Config) (*redisstate.Client, error) {
			client, _, err := redisstate.NewResilientClient(cfg)
			return client, err
		},
	} {
		t.Run(name, func(t *testing.T) {
			proxy, stalled := stallingRedis(t, addr)
			client, err := connect(redisstate.Config{Address: proxy, Timeout: 2 * time.Second})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { client.Close() })
			upstream := newStreamUpstream(t, "resp_s", "completed")
			_, gateway := streamGateway(t, responses.NewRedisStore(client, "test:stall:", time.Minute), upstream)
			stalled.Store(true)
			start := time.Now()
			_, leave := openStream(t, gateway, "response.in_progress")
			if took := time.Since(start); took > time.Second {
				t.Errorf("the first two events took %s", took)
			}
			leave()
		})
	}
}

// Redis at its memory cap refuses an answer, and the caller is told.
func TestStoredResponse_FullRedisRefusesTheAnswer(t *testing.T) {
	binary, err := exec.LookPath("redis-server")
	if err != nil {
		t.Skip("no redis-server: the test needs a Redis of its own to fill")
	}
	addr := fmt.Sprintf("127.0.0.1:%d", freePort(t))
	server := exec.Command(binary, "--bind", "127.0.0.1", "--port", addr[len("127.0.0.1:"):], "--save", "", "--maxmemory", "4mb", "--maxmemory-policy", "noeviction")
	if err := server.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = server.Process.Signal(os.Interrupt); _ = server.Wait() })
	var client *redisstate.Client
	for deadline := time.Now().Add(20 * time.Second); client == nil; time.Sleep(50 * time.Millisecond) {
		if client, err = redisstate.NewClient(redisstate.Config{Address: addr}); err != nil && time.Now().After(deadline) {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() { client.Close() })
	for i := 0; client.Redis().Set(t.Context(), fmt.Sprint("fill:", i), strings.Repeat("x", 100<<10), 0).Err() == nil; i++ {
		if i > 100 {
			t.Fatal("Redis did not fill")
		}
	}
	before := client.Redis().DBSize(t.Context()).Val()
	upstream := newStreamUpstream(t, "resp_s", "completed")
	_, gateway := streamGateway(t, responses.NewRedisStore(client, "test:full:", time.Minute), upstream)
	resp, err := gateway.Client().Post(gateway.URL+"/v1/responses", "application/json", strings.NewReader(`{"model":"m","input":"hi"}`))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), `"store":false`) {
		t.Errorf("%d %s, want the answer with store false", resp.StatusCode, body)
	}
	if after := client.Redis().DBSize(t.Context()).Val(); after != before {
		t.Errorf("%d keys, want %d: Redis kept the answer", after, before)
	}
}
