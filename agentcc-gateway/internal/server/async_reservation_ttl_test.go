package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestAsyncResultTTL(t *testing.T) {
	for _, tc := range []struct {
		header string
		want   time.Duration
	}{
		{"", async.DefaultResultTTL},
		{"soon", async.DefaultResultTTL},
		{"0", async.DefaultResultTTL},
		{"-5", async.DefaultResultTTL},
		{"-99999999999999999999", async.DefaultResultTTL},
		{"60", time.Minute},
		{"31536000", async.MaxResultTTL},
		{"31536001", async.MaxResultTTL},
		{"9223372036", async.MaxResultTTL},
		{"9223372036854775807", async.MaxResultTTL},
		{"99999999999999999999", async.MaxResultTTL},
	} {
		if got := asyncResultTTL(tc.header); got != tc.want {
			t.Errorf("asyncResultTTL(%q) = %v, want %v", tc.header, got, tc.want)
		}
	}
}

// submitReservedAsync submits an async request that holds reservation id on
// acct, then ends the request as ChatCompletion does: it releases what the
// request still holds.
func submitReservedAsync(h *Handlers, key, model string, acct *accountpool.Account, id string, header map[string]string) *httptest.ResponseRecorder {
	r := asyncCallerRequest(http.MethodPost, "", key)
	r.Header.Set("x-agentcc-async", "true")
	for name, value := range header {
		r.Header.Set(name, value)
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = model
	rc.Request = &models.ChatCompletionRequest{
		Model:    model,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	rc.Metadata["key_type"] = "internal"
	rc.Metadata["key_org_id"] = acct.WorkspaceID
	rc.Metadata["account_pool_id"] = acct.ID
	rc.Metadata[accountPoolReservationKey] = id
	setAuthMetadataFromRequest(rc, r)
	w := httptest.NewRecorder()
	asyncSubmit(h, w, r, rc)
	h.releaseAccountPoolReservation(rc)
	return w
}

func acceptedJobID(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	var accepted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &accepted); w.Code != http.StatusAccepted || err != nil || accepted.JobID == "" {
		t.Fatalf("submit = %d %s, want 202 with a job", w.Code, w.Body.String())
	}
	return accepted.JobID
}

func TestAsyncSubmitHoldsAHugeResultTTL(t *testing.T) {
	h := asyncCallerHandlers()
	w := submitReservedAsync(h, "synthetic-a", "synthetic-model", &accountpool.Account{}, "", map[string]string{"x-agentcc-async-job-result-ttl": "9223372036"})
	job := h.asyncStore.Get(acceptedJobID(t, w))
	if job == nil {
		t.Fatal("the accepted job is not stored")
	}
	if job.TTL != async.MaxResultTTL || !job.ExpiresAt.After(time.Now()) {
		t.Fatalf("TTL = %v, ExpiresAt = %v, want %v and a time ahead", job.TTL, job.ExpiresAt, async.MaxResultTTL)
	}
}

// A queued job keeps its request's reservation after the 202, and deleting the
// job before it runs releases it, on the in-memory store and on a shared one.
func TestAsyncQueuedJobHoldsReservationUntilDeleted(t *testing.T) {
	for _, name := range []string{"memory", "shared"} {
		t.Run(name, func(t *testing.T) {
			h := asyncCallerHandlers()
			if name == "shared" {
				addr := os.Getenv("TEST_REDIS_ADDR")
				if addr == "" {
					t.Skip("TEST_REDIS_ADDR not set")
				}
				client, prefix := batchtest.RedisNamespace(t, addr)
				h.asyncStore = async.NewRedisStore(client, prefix+"async:v1:")
				h.asyncWorker = async.NewWorker(h.asyncStore, async.WorkerConfig{MaxWorkers: 1})
			}
			_, mgr, acct := newAccountPoolQuotaHandlers(t)
			h.accountPoolMgr = mgr
			id, ok := mgr.Quota().Reserve(acct, 1000, 0)
			if !ok || id == "" {
				t.Fatalf("Reserve = (%q, %v), want a reservation", id, ok)
			}

			jobID := acceptedJobID(t, submitReservedAsync(h, "synthetic-a", "synthetic-model", acct, id, nil))
			if got := mgr.Quota().ReservationAccount(id); got != acct.ID {
				t.Fatalf("after the 202 the reservation is on %q, want %q", got, acct.ID)
			}
			w := httptest.NewRecorder()
			asyncDelete(h)(w, asyncCallerRequest(http.MethodDelete, jobID, "synthetic-a"))
			if w.Code != http.StatusOK {
				t.Fatalf("delete = %d %s, want 200", w.Code, w.Body.String())
			}
			if got := mgr.Quota().ReservationAccount(id); got != "" {
				t.Fatalf("the deleted job still holds the reservation on %q", got)
			}
		})
	}
}

// beforeFirstScript is a Redis hook that calls run once, before the first
// script the client sends. The scripts that run causes go through.
type beforeFirstScript struct {
	fired atomic.Bool
	run   func()
}

func (h *beforeFirstScript) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h *beforeFirstScript) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "evalsha" && h.fired.CompareAndSwap(false, true) {
			h.run()
		}
		return next(ctx, cmd)
	}
}

func (h *beforeFirstScript) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

// A job that a worker claims before the delete removes it is still running
// after the delete, so the delete leaves its reservation. On the shared store
// the claim comes between the delete request and the script that removes the job.
func TestAsyncClaimedJobKeepsReservationAfterDelete(t *testing.T) {
	for _, name := range []string{"memory", "shared"} {
		t.Run(name, func(t *testing.T) {
			started := make(chan struct{})
			finish := make(chan struct{})
			// The provider call does not end when the delete cancels it.
			call := func() error {
				close(started)
				<-finish
				return models.ErrInternal("ended by the test")
			}

			h := asyncCallerHandlers()
			var redisClient redis.UniversalClient
			if name == "shared" {
				addr := os.Getenv("TEST_REDIS_ADDR")
				if addr == "" {
					t.Skip("TEST_REDIS_ADDR not set")
				}
				client, prefix := batchtest.RedisNamespace(t, addr)
				h.asyncStore = async.NewRedisStore(client, prefix+"async:v1:")
				h.asyncWorker = async.NewWorker(h.asyncStore, async.WorkerConfig{
					MaxWorkers: 1,
					ProviderFn: func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
						return nil, nil, call()
					},
				})
				redisClient = client.Redis()
			}
			_, mgr, acct := newAccountPoolQuotaHandlers(t)
			h.accountPoolMgr = mgr
			id, ok := mgr.Quota().Reserve(acct, 1000, 0)
			if !ok || id == "" {
				t.Fatalf("Reserve = (%q, %v), want a reservation", id, ok)
			}

			now := time.Now()
			job := &async.Job{
				ID:        async.GenerateJobID(),
				Status:    async.StatusQueued,
				OrgID:     "org-a",
				Principal: "org:org-a",
				Metadata:  map[string]string{"account_pool_id": acct.ID, accountPoolReservationKey: id},
				Exec:      func(context.Context) (*async.Execution, error) { return nil, call() },
				CreatedAt: now,
				ExpiresAt: now.Add(time.Hour),
			}
			if err := h.asyncWorker.SubmitErr(job); err != nil {
				t.Fatalf("SubmitErr: %v", err)
			}
			defer func() {
				close(finish)
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				if err := h.asyncWorker.Drain(ctx); err != nil {
					t.Errorf("Drain: %v", err)
				}
			}()
			claimed := false
			claim := func() {
				h.asyncWorker.Start()
				select {
				case <-started:
					claimed = true
				case <-time.After(3 * time.Second):
				}
			}
			if redisClient != nil {
				redisClient.AddHook(&beforeFirstScript{run: claim})
			} else {
				claim()
			}

			w := httptest.NewRecorder()
			asyncDelete(h)(w, asyncCallerRequest(http.MethodDelete, job.ID, "synthetic-a"))
			if !claimed {
				t.Fatal("the worker did not claim the job before the delete")
			}
			if w.Code != http.StatusOK {
				t.Fatalf("delete = %d %s, want 200", w.Code, w.Body.String())
			}
			if h.asyncStore.Get(job.ID) != nil {
				t.Fatal("the deleted job is still stored")
			}
			if got := mgr.Quota().ReservationAccount(id); got != acct.ID {
				t.Fatalf("while the provider call runs the reservation is on %q, want %q", got, acct.ID)
			}
		})
	}
}

// A job the shared store does not take leaves the reservation with its request.
func TestAsyncRefusedSharedSubmitReleasesReservation(t *testing.T) {
	h := asyncCallerHandlers()
	h.asyncStore = async.NewRedisStore(nil, "test:async:refused:")
	h.asyncWorker = async.NewWorker(h.asyncStore, async.WorkerConfig{MaxWorkers: 1})
	_, mgr, acct := newAccountPoolQuotaHandlers(t)
	h.accountPoolMgr = mgr
	id, ok := mgr.Quota().Reserve(acct, 1000, 0)
	if !ok || id == "" {
		t.Fatalf("Reserve = (%q, %v), want a reservation", id, ok)
	}

	w := submitReservedAsync(h, "synthetic-a", "synthetic-model", acct, id, nil)
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("submit = %d %s, want 503", w.Code, w.Body.String())
	}
	if got := mgr.Quota().ReservationAccount(id); got != "" {
		t.Fatalf("the refused request still holds the reservation on %q", got)
	}
}

// On a shared store the job holds the reservation while its provider call
// runs, and releases it when it ends.
func TestAsyncSharedJobHoldsReservationUntilItEnds(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	started := make(chan struct{}, 1)
	finish := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		select {
		case started <- struct{}{}:
		default:
		}
		<-finish
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-held","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}`))
	}))
	defer upstream.Close()
	end := sync.OnceFunc(func() { close(finish) })
	defer end()

	client, prefix := batchtest.RedisNamespace(t, addr)
	srv, _ := newSharedStoreReplica(t, upstream.URL, client, prefix)
	if srv.accountPoolMgr == nil {
		t.Fatal("the server has no account pool manager")
	}
	quota := srv.accountPoolMgr.Quota()
	acct := &accountpool.Account{ID: "acct-async-shared", WorkspaceID: "alpha", Provider: "openai", DailyTokenCap: 1000}
	id, ok := quota.Reserve(acct, 1000, 0)
	if !ok || id == "" {
		t.Fatalf("Reserve = (%q, %v), want a reservation", id, ok)
	}

	jobID := acceptedJobID(t, submitReservedAsync(srv.handlers, replicaOwnerToken, "gpt-4o", acct, id, nil))
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatalf("the job did not reach the provider: %+v", srv.handlers.asyncStore.Get(jobID))
	}
	if got := quota.ReservationAccount(id); got != acct.ID {
		t.Fatalf("while the job runs the reservation is on %q, want %q", got, acct.ID)
	}

	end()
	deadline := time.Now().Add(5 * time.Second)
	for quota.ReservationAccount(id) != "" && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if got := quota.ReservationAccount(id); got != "" {
		t.Fatalf("the finished job still holds the reservation on %q", got)
	}
}
