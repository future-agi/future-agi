package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type failingScheduledStore struct {
	err error
}

func (s *failingScheduledStore) Create(*scheduled.ScheduledJob) error { return s.err }
func (s *failingScheduledStore) Get(string) (*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) GetForOrg(string, string) (*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) GetForPrincipal(string, string) (*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) CancelForPrincipal(string, string) (*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) Update(*scheduled.ScheduledJob) error { return s.err }
func (s *failingScheduledStore) Delete(string) error                  { return s.err }
func (s *failingScheduledStore) ListByOrg(string, string, int) ([]*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) ListByPrincipal(string, string, int) ([]*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) GetDueJobs(time.Time, int) ([]*scheduled.ScheduledJob, error) {
	return nil, s.err
}
func (s *failingScheduledStore) Claim(string) (*scheduled.ScheduledJob, bool) { return nil, false }
func (s *failingScheduledStore) CountPendingByOrg(string) int                 { return 0 }
func (s *failingScheduledStore) GarbageCollect(time.Time)                     {}

// When the shared scheduled store is unavailable, read/list/cancel/submit
// return 503 instead of masquerading as 404 Not Found or leaking internals.
func TestScheduledHTTP_StoreUnavailableReturns503(t *testing.T) {
	keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Key: "org-a-token", Metadata: map[string]string{"org_id": "org-a"}},
	}})
	h := &Handlers{
		scheduledStore:         &failingScheduledStore{err: &scheduled.StoreError{Op: "op", CircuitOpen: true}},
		scheduledRetryAttempts: 1,
		keyStore:               keys,
	}

	call := func(method, path, body string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, path, strings.NewReader(body))
		r.Header.Set("Authorization", "Bearer org-a-token")
		w := httptest.NewRecorder()
		switch {
		case method == http.MethodPost:
			h.SubmitScheduled(w, r)
		case method == http.MethodGet && path == "/v1/scheduled":
			h.ListScheduledJobs(w, r)
		case method == http.MethodGet:
			h.GetScheduledJob(w, r)
		default:
			h.CancelScheduledJob(w, r)
		}
		return w
	}

	for _, tc := range []struct {
		name, method, path, body string
	}{
		{"submit", http.MethodPost, "/v1/scheduled", `{"delay":"1h","request":{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}}`},
		{"get", http.MethodGet, "/v1/scheduled/sched-1", ""},
		{"list", http.MethodGet, "/v1/scheduled", ""},
		{"cancel", http.MethodDelete, "/v1/scheduled/sched-1", ""},
	} {
		w := call(tc.method, tc.path, tc.body)
		if w.Code != http.StatusServiceUnavailable {
			t.Errorf("%s: status = %d body=%s, want 503", tc.name, w.Code, w.Body.String())
		}
		if !strings.Contains(w.Body.String(), "store_unavailable") {
			t.Errorf("%s: body = %s, want code store_unavailable", tc.name, w.Body.String())
		}
	}
}

func newScheduledRedisReplica(t *testing.T, upstreamURL string, client *redisstate.Client, prefix string) (*Server, func() error) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Redis.Prefix = prefix
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Key: "sched-foreign-token", KeyType: "internal", Metadata: map[string]string{"org_id": "beta"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "fixture-operator-provider",
		BaseURL:   upstreamURL,
		Models:    []string{"gpt-4o"},
	}
	cfg.Routing.Scheduled.Enabled = true
	cfg.Routing.Scheduled.WorkerCount = 1
	cfg.Routing.Scheduled.RetryAttempts = 1
	cfg.Routing.Scheduled.RetryBackoff = 50 * time.Millisecond

	keys := auth.NewKeyStore(cfg.Auth)
	keys.LoadFromHashes([]auth.SyncedKey{{
		ID:       "replica-synced-key",
		KeyHash:  auth.HashKey("sched-owner-token"),
		Metadata: map[string]string{"org_id": "alpha"},
	}})
	orgs := tenant.NewStore()
	orgs.Set("alpha", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "fixture-org-provider", Models: []string{"gpt-4o"}},
	}})
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	engine := pipeline.NewEngine(authplugin.New(keys, cfg.Auth.Enabled))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), orgs, nil, client)
	srv.ready.Store(true)
	var stopOnce sync.Once
	var stopErr error
	shutdown := func() error {
		stopOnce.Do(func() {
			stopErr = srv.Shutdown(context.Background())
		})
		return stopErr
	}
	t.Cleanup(func() { _ = shutdown() })
	return srv, shutdown
}

func newScheduledRedisClient(t *testing.T) (*redisstate.Client, string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, PoolSize: 20, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:srvsched:%d:%s:", time.Now().UnixNano(), strings.ReplaceAll(t.Name(), "/", "_"))
	t.Cleanup(func() {
		defer client.Close()
		ctx := context.Background()
		var cursor uint64
		for {
			keys, next, err := client.Redis().Scan(ctx, cursor, prefix+"*", 1000).Result()
			if err != nil {
				t.Error(err)
				return
			}
			if len(keys) > 0 {
				if err := client.Redis().Del(ctx, keys...).Err(); err != nil {
					t.Error(err)
				}
			}
			cursor = next
			if cursor == 0 {
				return
			}
		}
	})
	return client, prefix
}

func scheduledHTTP(srv *Server, method, path, token, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.RemoteAddr = "127.0.0.1:12345"
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func TestScheduledHTTP_CreateOnAReadAndCancelOnB(t *testing.T) {
	client, prefix := newScheduledRedisClient(t)
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"model":"gpt-4o","choices":[{"message":{"role":"assistant","content":"ok"}}]}`)
	}))
	t.Cleanup(up.Close)

	replicaA, _ := newScheduledRedisReplica(t, up.URL, client, prefix)
	replicaB, _ := newScheduledRedisReplica(t, up.URL, client, prefix)

	created := scheduledHTTP(replicaA, http.MethodPost, "/v1/scheduled", "sched-owner-token",
		`{"delay":"1h","request":{"model":"gpt-4o","messages":[{"role":"user","content":"hello"}]}}`)
	if created.Code != http.StatusCreated {
		t.Fatalf("POST /v1/scheduled on replica A: %d %s", created.Code, created.Body.String())
	}
	if strings.Contains(created.Body.String(), auth.HashKey("sched-owner-token")) {
		t.Fatal("POST /v1/scheduled response leaked key digest")
	}
	var job struct {
		ID     string `json:"id"`
		Status string `json:"status"`
	}
	if err := json.Unmarshal(created.Body.Bytes(), &job); err != nil || job.ID == "" {
		t.Fatalf("invalid create response: %s", created.Body.String())
	}

	// Replica B sees the job on GET and LIST for its owner, and hides it from another org.
	gotB := scheduledHTTP(replicaB, http.MethodGet, "/v1/scheduled/"+job.ID, "sched-owner-token", "")
	if gotB.Code != http.StatusOK {
		t.Fatalf("GET on replica B: %d %s", gotB.Code, gotB.Body.String())
	}
	listB := scheduledHTTP(replicaB, http.MethodGet, "/v1/scheduled", "sched-owner-token", "")
	if listB.Code != http.StatusOK || !strings.Contains(listB.Body.String(), job.ID) {
		t.Fatalf("LIST on replica B: %d %s", listB.Code, listB.Body.String())
	}
	if foreignGet := scheduledHTTP(replicaB, http.MethodGet, "/v1/scheduled/"+job.ID, "sched-foreign-token", ""); foreignGet.Code != http.StatusNotFound {
		t.Fatalf("foreign GET on replica B = %d, want 404", foreignGet.Code)
	}
	if foreignDel := scheduledHTTP(replicaB, http.MethodDelete, "/v1/scheduled/"+job.ID, "sched-foreign-token", ""); foreignDel.Code != http.StatusNotFound {
		t.Fatalf("foreign DELETE on replica B = %d, want 404", foreignDel.Code)
	}

	// Owner cancels on replica B; replica A immediately observes cancelled status.
	cancelledB := scheduledHTTP(replicaB, http.MethodDelete, "/v1/scheduled/"+job.ID, "sched-owner-token", "")
	if cancelledB.Code != http.StatusOK || !strings.Contains(cancelledB.Body.String(), `"cancelled"`) {
		t.Fatalf("DELETE on replica B: %d %s", cancelledB.Code, cancelledB.Body.String())
	}
	gotA := scheduledHTTP(replicaA, http.MethodGet, "/v1/scheduled/"+job.ID, "sched-owner-token", "")
	if gotA.Code != http.StatusOK || !strings.Contains(gotA.Body.String(), `"cancelled"`) {
		t.Fatalf("GET on replica A after cancel: %d %s", gotA.Code, gotA.Body.String())
	}
}

func TestScheduledHTTP_RunsOnceAfterOwnerReplicaRestarts(t *testing.T) {
	client, prefix := newScheduledRedisClient(t)
	var upstreamCalls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Each replica's registry runs a background connectivity check that
		// GETs /v1/models on a local provider; only chat completions are
		// executions of the scheduled job.
		if r.Method != http.MethodPost || !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			http.NotFound(w, r)
			return
		}
		upstreamCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"model":"gpt-4o","choices":[{"message":{"role":"assistant","content":"from-survivor"}}]}`)
	}))
	t.Cleanup(up.Close)

	replicaA, shutdownA := newScheduledRedisReplica(t, up.URL, client, prefix)
	replicaB, _ := newScheduledRedisReplica(t, up.URL, client, prefix)

	runAt := time.Now().Add(2 * time.Second).Truncate(time.Second).Add(time.Second).UTC().Format(time.RFC3339)
	body := fmt.Sprintf(`{"scheduled_at":%q,"request":{"model":"gpt-4o","messages":[{"role":"user","content":"ping"}]}}`, runAt)
	created := scheduledHTTP(replicaA, http.MethodPost, "/v1/scheduled", "sched-owner-token", body)
	if created.Code != http.StatusCreated {
		t.Fatalf("POST /v1/scheduled on replica A: %d %s", created.Code, created.Body.String())
	}
	var job struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(created.Body.Bytes(), &job); err != nil || job.ID == "" {
		t.Fatalf("invalid create response: %s", created.Body.String())
	}

	// Shut down the owning replica before the job becomes due.
	if err := shutdownA(); err != nil {
		t.Fatalf("replica A shutdown: %v", err)
	}

	// Replica B picks up the job when due, authenticates via the persisted
	// key digest, executes it once, and serves the completed result.
	deadline := time.Now().Add(15 * time.Second)
	for {
		gotB := scheduledHTTP(replicaB, http.MethodGet, "/v1/scheduled/"+job.ID, "sched-owner-token", "")
		if gotB.Code == http.StatusOK && strings.Contains(gotB.Body.String(), `"completed"`) {
			if !strings.Contains(gotB.Body.String(), "from-survivor") {
				t.Fatalf("completed job missing upstream response: %s", gotB.Body.String())
			}
			break
		}
		if gotB.Code == http.StatusOK && strings.Contains(gotB.Body.String(), `"failed"`) {
			t.Fatalf("job failed on surviving replica: %s", gotB.Body.String())
		}
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for replica B to complete job; last=%d %s", gotB.Code, gotB.Body.String())
		}
		time.Sleep(100 * time.Millisecond)
	}

	if got := upstreamCalls.Load(); got != 1 {
		t.Fatalf("upstream calls = %d, want 1", got)
	}
}
