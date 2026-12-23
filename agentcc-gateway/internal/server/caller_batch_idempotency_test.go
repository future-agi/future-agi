package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

var callerIdemBody = map[string]any{
	"max_concurrency": 2,
	"requests": []map[string]any{
		{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "alpha"}}},
		{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "beta"}}},
	},
}

// callerIdemSubmit posts callerIdemBody (or body) to /v1/batches with key as
// the Idempotency-Key and returns the status and the batch id answered.
func callerIdemSubmit(t *testing.T, srv *Server, raw string, body any, key string) (int, string) {
	t.Helper()
	w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", raw, body, batchIdempotencyKeyHeader, key)
	var resp struct {
		ID string `json:"batch_id"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	return w.Code, resp.ID
}

// callerIdemStatus reads id's status on /v1/batches/{id} with raw.
func callerIdemStatus(t *testing.T, srv *Server, raw, id string) (int, string) {
	t.Helper()
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+id, raw, nil)
	var st struct {
		Status string `json:"status"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &st)
	return w.Code, st.Status
}

func callerIdemAwait(t *testing.T, srv *Server, raw, id string, done func(string) bool) string {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		code, status := callerIdemStatus(t, srv, raw, id)
		if code != http.StatusOK {
			t.Fatalf("GET /v1/batches/%s = %d, want 200", id, code)
		}
		if done(status) {
			return status
		}
		if time.Now().After(deadline) {
			t.Fatalf("batch %s still %q", id, status)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// POST /v1/batches with a caller key honours Idempotency-Key: retries (also
// concurrent ones) answer the first batch and run nothing again, a different
// payload is 422, another key of the same org or of another org gets its own
// batch, and a malformed key is 400.
func TestCallerBatchIdempotencyKey(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, ks, _ := newCallerAPITestServer(t, up.URL)
	keyA1, rawA1 := ks.Create("orgA-idem-1", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	keyA1.KeyType = "internal"
	keyA2, rawA2 := ks.Create("orgA-idem-2", "bob", nil, nil, map[string]string{"org_id": "org-a"})
	keyA2.KeyType = "internal"
	keyB1, rawB1 := ks.Create("orgB-idem-1", "carol", nil, nil, map[string]string{"org_id": "org-b"})
	keyB1.KeyType = "internal"
	keyNoOrg, rawNoOrg := ks.Create("no-org-idem", "dave", nil, nil, nil)
	keyNoOrg.KeyType = "internal"

	const workers = 4
	ids, codes := make([]string, workers), make([]int, workers)
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			codes[i], ids[i] = callerIdemSubmit(t, srv, rawA1, callerIdemBody, "caller-idem-key-1")
		}(i)
	}
	wg.Wait()
	first := ids[0]
	for i := range ids {
		if codes[i] != http.StatusAccepted || ids[i] == "" || ids[i] != first {
			t.Fatalf("concurrent submit %d: %d %q, want 202 and one batch id (%q)", i, codes[i], ids[i], first)
		}
	}
	callerIdemAwait(t, srv, rawA1, first, func(s string) bool { return s == "completed" })
	if got := up.calls.Load(); got != 2 {
		t.Fatalf("upstream calls after %d concurrent submits = %d, want 2", workers, got)
	}

	if code, id := callerIdemSubmit(t, srv, rawA1, callerIdemBody, "caller-idem-key-1"); code != http.StatusAccepted || id != first {
		t.Fatalf("retry after completion: %d %q, want 202 and %q", code, id, first)
	}
	if got := up.calls.Load(); got != 2 {
		t.Fatalf("upstream calls after a retry = %d, want 2", got)
	}

	other := map[string]any{"requests": []map[string]any{
		{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "different"}}},
	}}
	w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, other, batchIdempotencyKeyHeader, "caller-idem-key-1")
	if w.Code != http.StatusUnprocessableEntity || !strings.Contains(w.Body.String(), "idempotency_key_reused") {
		t.Fatalf("same key, other payload: %d %s, want 422 idempotency_key_reused", w.Code, w.Body.String())
	}

	for name, raw := range map[string]string{"same-org-other-key": rawA2, "other-org-key": rawB1} {
		code, id := callerIdemSubmit(t, srv, raw, callerIdemBody, "caller-idem-key-1")
		if code != http.StatusAccepted || id == "" || id == first {
			t.Fatalf("%s with the same Idempotency-Key: %d %q, want 202 and a batch other than %q", name, code, id, first)
		}
		if code, _ := callerIdemStatus(t, srv, raw, first); code != http.StatusNotFound {
			t.Fatalf("%s reads the first key's batch: %d, want 404", name, code)
		}
	}

	// A key with no org reads and retries its own keyed batch.
	code, noOrgID := callerIdemSubmit(t, srv, rawNoOrg, callerIdemBody, "caller-idem-key-1")
	if code != http.StatusAccepted || noOrgID == "" {
		t.Fatalf("no-org key submit: %d %q", code, noOrgID)
	}
	callerIdemAwait(t, srv, rawNoOrg, noOrgID, func(s string) bool { return s == "completed" })
	if code, id := callerIdemSubmit(t, srv, rawNoOrg, callerIdemBody, "caller-idem-key-1"); code != http.StatusAccepted || id != noOrgID {
		t.Fatalf("no-org key retry: %d %q, want 202 and %q", code, id, noOrgID)
	}

	for _, good := range []string{"nightly/2026-12-22 run", strings.Repeat("x", 200)} {
		if code, _ := callerIdemSubmit(t, srv, rawA1, callerIdemBody, good); code != http.StatusAccepted {
			t.Errorf("Idempotency-Key %q: %d, want 202", good, code)
		}
	}
	// A batch that does not exist answers the /v1 error object.
	for path, method := range map[string]string{"/v1/batches/none": http.MethodGet, "/v1/batches/none/cancel": http.MethodPost} {
		w := callerAPIReq(t, srv, method, path, rawA1, nil)
		if w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), `"code":"batch_not_found"`) {
			t.Errorf("%s %s: %d %s, want 404 batch_not_found", method, path, w.Code, w.Body.String())
		}
	}
	for _, bad := range []string{strings.Repeat("x", batch.IdempotencyKeyMaxLen+1), "bad\tkey"} {
		if code, _ := callerIdemSubmit(t, srv, rawA1, callerIdemBody, bad); code != http.StatusBadRequest {
			t.Fatalf("malformed Idempotency-Key %q: %d, want 400", bad, code)
		}
	}
}

// With Redis, a keyed caller batch lives in the replicated store: the retry
// answers it, its key reads and cancels it, and another key of the org can do
// neither.
func TestCallerBatchIdempotencyKeyReplicated(t *testing.T) {
	connect, prefix := clusterBatchRedis(t)
	release := make(chan struct{})
	var releaseOnce sync.Once
	var mu sync.Mutex
	calls := 0
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","data":[]}`))
			return
		}
		mu.Lock()
		calls++
		mu.Unlock()
		select {
		case <-release:
		case <-r.Context().Done():
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-idem","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}`))
	}))
	t.Cleanup(up.Close)
	// Runs before up.Close, so a failed test never leaves a handler waiting.
	t.Cleanup(func() { releaseOnce.Do(func() { close(release) }) })

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = "admin-caller-api-token"
	cfg.Redis.Prefix = prefix
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "sk-upstream-test", APIFormat: "openai", Models: []string{"gpt-4o"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(ks, true)), ks, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil, connect())
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	if !srv.batchProcessor.HasReplicatedStore() {
		t.Fatal("the Redis-backed server has no replicated batch store")
	}

	keyA1, rawA1 := ks.Create("orgA-idem-r1", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	keyA1.KeyType = "internal"
	keyA2, rawA2 := ks.Create("orgA-idem-r2", "bob", nil, nil, map[string]string{"org_id": "org-a"})
	keyA2.KeyType = "internal"

	code, first := callerIdemSubmit(t, srv, rawA1, callerIdemBody, "caller-idem-redis-1")
	if code != http.StatusAccepted || first == "" {
		t.Fatalf("keyed submit: %d %q", code, first)
	}
	if code, id := callerIdemSubmit(t, srv, rawA1, callerIdemBody, "caller-idem-redis-1"); code != http.StatusAccepted || id != first {
		t.Fatalf("retry: %d %q, want 202 and %q", code, id, first)
	}
	code, otherID := callerIdemSubmit(t, srv, rawA2, callerIdemBody, "caller-idem-redis-1")
	if code != http.StatusAccepted || otherID == "" || otherID == first {
		t.Fatalf("same org, other key: %d %q, want 202 and its own batch", code, otherID)
	}
	if code, _ := callerIdemStatus(t, srv, rawA2, first); code != http.StatusNotFound {
		t.Fatalf("other key reads the batch: %d, want 404", code)
	}
	if w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches/"+first+"/cancel", rawA2, nil); w.Code != http.StatusNotFound {
		t.Fatalf("other key cancels the batch: %d %s, want 404", w.Code, w.Body.String())
	}
	if code, status := callerIdemStatus(t, srv, rawA1, first); code != http.StatusOK || status != "processing" {
		t.Fatalf("own read while running: %d %q, want 200 processing", code, status)
	}
	if w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches/"+first+"/cancel", rawA1, nil); w.Code != http.StatusOK {
		t.Fatalf("own cancel: %d %s, want 200", w.Code, w.Body.String())
	}
	callerIdemAwait(t, srv, rawA1, first, func(s string) bool { return s == "cancelled" })
	releaseOnce.Do(func() { close(release) })
	callsNow := func() int {
		mu.Lock()
		defer mu.Unlock()
		return calls
	}
	if n := callsNow(); n > 4 {
		t.Fatalf("upstream got %d item calls for two batches of two items", n)
	}

	// A keyed caller batch in the replicated store runs its items as the
	// submitter and completes; a retry answers it and runs nothing again.
	// Wait for the other key's batch first, so the call count settles.
	callerIdemAwait(t, srv, rawA2, otherID, func(s string) bool { return s != "processing" })
	runBody := map[string]any{"requests": []map[string]any{
		{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "run-one"}}},
		{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "run-two"}}},
	}}
	before := callsNow()
	code, runID := callerIdemSubmit(t, srv, rawA1, runBody, "caller-idem-redis-run")
	if code != http.StatusAccepted || runID == "" {
		t.Fatalf("keyed submit to run: %d %q", code, runID)
	}
	callerIdemAwait(t, srv, rawA1, runID, func(s string) bool { return s != "processing" })
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+runID, rawA1, nil)
	var got struct {
		Status  string `json:"status"`
		Results []struct {
			Status string `json:"status"`
			Error  any    `json:"error"`
		} `json:"results"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil || got.Status != "completed" || len(got.Results) != 2 {
		t.Fatalf("keyed batch read: %s", w.Body.String())
	}
	for i, r := range got.Results {
		if r.Status != "success" {
			t.Fatalf("item %d: %q %v, want success", i, r.Status, r.Error)
		}
	}
	if n := callsNow() - before; n != 2 {
		t.Fatalf("the keyed batch made %d upstream calls for 2 items", n)
	}
	if code, id := callerIdemSubmit(t, srv, rawA1, runBody, "caller-idem-redis-run"); code != http.StatusAccepted || id != runID {
		t.Fatalf("retry of the completed batch: %d %q, want 202 and %q", code, id, runID)
	}
	if n := callsNow() - before; n != 2 {
		t.Fatalf("the retry ran %d more upstream calls, want none", n-2)
	}

	// Idempotent Redis batches must appear in both GET /v1/batches (scoped to
	// caller key) and GET /-/batches (cluster admin inventory).
	listKeyW := callerAPIReq(t, srv, http.MethodGet, "/v1/batches", rawA1, nil)
	if listKeyW.Code != http.StatusOK {
		t.Fatalf("GET /v1/batches = %d %s, want 200", listKeyW.Code, listKeyW.Body.String())
	}
	var listKeyResp struct {
		Batches []struct {
			ID     string `json:"batch_id"`
			Status string `json:"status"`
			KeyID  string `json:"key_id"`
		} `json:"batches"`
	}
	if err := json.Unmarshal(listKeyW.Body.Bytes(), &listKeyResp); err != nil {
		t.Fatalf("decode GET /v1/batches: %v", err)
	}
	foundA1 := map[string]bool{}
	for _, b := range listKeyResp.Batches {
		foundA1[b.ID] = true
		if b.KeyID != keyA1.ID {
			t.Errorf("GET /v1/batches leaked another key's batch: %+v", b)
		}
	}
	if !foundA1[first] || !foundA1[runID] || foundA1[otherID] {
		t.Fatalf("GET /v1/batches for keyA1 = %v; want %s and %s, without %s", foundA1, first, runID, otherID)
	}

	adminReq := httptest.NewRequest(http.MethodGet, "/-/batches", nil)
	adminReq.Header.Set("Authorization", "Bearer "+cfg.Admin.Token)
	adminW := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(adminW, adminReq)
	if adminW.Code != http.StatusOK {
		t.Fatalf("GET /-/batches = %d %s, want 200", adminW.Code, adminW.Body.String())
	}
	var adminResp struct {
		Batches []struct {
			ID string `json:"batch_id"`
		} `json:"batches"`
	}
	if err := json.Unmarshal(adminW.Body.Bytes(), &adminResp); err != nil {
		t.Fatalf("decode GET /-/batches: %v", err)
	}
	foundAdmin := map[string]bool{}
	for _, b := range adminResp.Batches {
		foundAdmin[b.ID] = true
	}
	for _, wantID := range []string{first, otherID, runID} {
		if !foundAdmin[wantID] {
			t.Errorf("GET /-/batches missing idempotent batch %s (got %v)", wantID, foundAdmin)
		}
	}
}
