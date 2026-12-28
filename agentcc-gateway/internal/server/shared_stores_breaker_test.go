package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// The state stores (files, responses, async jobs, batches, MCP sessions, A2A
// tasks) trip a circuit breaker of their own: when it opens, their routes fail
// closed while the breaker that credits, budgets and rate limits use stays
// closed.
func TestSharedStores_StateStoresTripTheirOwnRedisBreaker(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatalf("redis connect %s: %v", addr, err)
	}
	t.Cleanup(func() { _ = client.Close() }) // runs after the key cleanup below

	prefix := "agentcc:own-breaker-test:" + strconv.FormatInt(time.Now().UnixNano(), 10) + ":"
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var cursor uint64
		for {
			keys, next, err := client.Redis().Scan(ctx, cursor, prefix+"*", 200).Result()
			if err != nil {
				return
			}
			if len(keys) > 0 {
				_ = client.Redis().Del(ctx, keys...).Err()
			}
			if cursor = next; cursor == 0 {
				return
			}
		}
	})
	srv, _ := newSharedStoreReplica(t, "http://127.0.0.1:1", client, prefix)
	if srv.stateRedisClient == nil || srv.stateRedisClient == client {
		t.Fatal("the state stores use the main Redis client, want their own breaker")
	}

	if w := doReplicaHTTP(srv, http.MethodGet, "/v1/files", replicaOwnerToken, nil, nil); w.Code != http.StatusOK {
		t.Fatalf("GET /v1/files before the breaker opens = %d %s, want 200", w.Code, w.Body.String())
	}
	if _, err := srv.batchProcessor.GetFor("batch_000000000000000000000000", "alpha"); !errors.Is(err, batch.ErrNotFound) {
		t.Fatalf("batch GetFor before the breaker opens = %v, want ErrNotFound", err)
	}

	// The replica's async worker also polls through this breaker, and a poll
	// already in flight when it opens can close it again on success, so trip
	// it and retry the request until it answers with the breaker open.
	// Each request must answer 503 store_unavailable, the state store's own
	// refusal, and nothing else.
	tripped := func(name string, request func() *httptest.ResponseRecorder) {
		t.Helper()
		deadline := time.Now().Add(5 * time.Second)
		var w *httptest.ResponseRecorder
		for time.Now().Before(deadline) {
			for i := 0; i < 50 && srv.stateRedisClient.Available(); i++ {
				_ = srv.stateRedisClient.Do(func(redis.UniversalClient) error { return context.DeadlineExceeded })
			}
			w = request()
			if w.Code == http.StatusServiceUnavailable && strings.Contains(w.Body.String(), "store_unavailable") {
				return
			}
			time.Sleep(20 * time.Millisecond)
		}
		t.Fatalf("%s with the state breaker open = %d %s, want 503 store_unavailable", name, w.Code, w.Body.String())
	}
	asyncSubmit := func() *httptest.ResponseRecorder {
		return doReplicaHTTP(srv, http.MethodPost, "/v1/chat/completions", replicaOwnerToken,
			strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`),
			map[string]string{"Content-Type": "application/json", "x-agentcc-async": "true"},
		)
	}
	if w := asyncSubmit(); w.Code != http.StatusAccepted {
		t.Fatalf("async submit before the breaker opens = %d %s, want 202", w.Code, w.Body.String())
	}
	tripped("GET /v1/files", func() *httptest.ResponseRecorder {
		return doReplicaHTTP(srv, http.MethodGet, "/v1/files", replicaOwnerToken, nil, nil)
	})
	tripped("async POST /v1/chat/completions", asyncSubmit)
	{
		deadline := time.Now().Add(5 * time.Second)
		var lastErr error
		trippedBatch := false
		for time.Now().Before(deadline) {
			for i := 0; i < 50 && srv.stateRedisClient.Available(); i++ {
				_ = srv.stateRedisClient.Do(func(redis.UniversalClient) error { return context.DeadlineExceeded })
			}
			_, lastErr = srv.batchProcessor.GetFor("batch_000000000000000000000000", "alpha")
			var storeErr *batch.StoreError
			if errors.As(lastErr, &storeErr) && storeErr.CircuitOpen {
				trippedBatch = true
				break
			}
			time.Sleep(20 * time.Millisecond)
		}
		if !trippedBatch {
			t.Fatalf("batch GetFor with the state breaker open = %v, want StoreError with CircuitOpen", lastErr)
		}
	}
	if !client.Available() {
		t.Fatal("the state stores opened the breaker credits, budgets and rate limits use")
	}
}
