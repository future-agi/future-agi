package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
)

func TestCallerBatchIdempotencyKey(t *testing.T) {
	var upstreamCalls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			upstreamCalls.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"id":"chatcmpl-idem","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}`))
	}))
	t.Cleanup(up.Close)

	srv, ks, _ := newCallerAPITestServer(t, up.URL)
	keyA1, rawA1 := ks.Create("orgA-idem-1", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	keyA1.KeyType = "internal"
	keyA2, rawA2 := ks.Create("orgA-idem-2", "bob", nil, nil, map[string]string{"org_id": "org-a"})
	keyA2.KeyType = "internal"
	keyB1, rawB1 := ks.Create("orgB-idem-1", "carol", nil, nil, map[string]string{"org_id": "org-b"})
	keyB1.KeyType = "internal"

	body1 := map[string]any{
		"max_concurrency": 2,
		"requests": []map[string]any{
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "alpha"}}},
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "beta"}}},
		},
	}

	// 1. Concurrent identical retries with the same Idempotency-Key must return the same batch_id
	// and execute upstream calls only once per item (2 total).
	const workers = 4
	ids := make([]string, workers)
	codes := make([]int, workers)
	var wg sync.WaitGroup
	wg.Add(workers)
	for i := 0; i < workers; i++ {
		i := i
		go func() {
			defer wg.Done()
			w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, body1, "Idempotency-Key", "caller-idem-key-1")
			codes[i] = w.Code
			var resp struct {
				ID string `json:"batch_id"`
			}
			_ = json.Unmarshal(w.Body.Bytes(), &resp)
			ids[i] = resp.ID
		}()
	}
	wg.Wait()

	firstID := ids[0]
	if firstID == "" || !strings.HasPrefix(firstID, "batch-") {
		t.Fatalf("unexpected first batch_id %q (code=%d)", firstID, codes[0])
	}
	for i := 0; i < workers; i++ {
		if codes[i] != http.StatusAccepted || ids[i] != firstID {
			t.Fatalf("worker %d got code=%d id=%q, want 202 and %q", i, codes[i], ids[i], firstID)
		}
	}

	// Poll until completed via GET /v1/batches/{id}.
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		wGet := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+firstID, rawA1, nil)
		if wGet.Code != http.StatusOK {
			t.Fatalf("GET /v1/batches/%s status = %d, want 200; body=%s", firstID, wGet.Code, wGet.Body.String())
		}
		var st struct {
			Status string `json:"status"`
		}
		_ = json.Unmarshal(wGet.Body.Bytes(), &st)
		if st.Status == "completed" {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if got := upstreamCalls.Load(); got != 2 {
		t.Fatalf("upstream calls after 4 concurrent retries = %d, want 2", got)
	}

	// 2. Sequential retry after completion still returns the same batch_id without re-executing.
	wRetry := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, body1, "Idempotency-Key", "caller-idem-key-1")
	if wRetry.Code != http.StatusAccepted {
		t.Fatalf("sequential retry status = %d, want 202; body=%s", wRetry.Code, wRetry.Body.String())
	}
	var retryResp struct {
		ID string `json:"batch_id"`
	}
	_ = json.Unmarshal(wRetry.Body.Bytes(), &retryResp)
	if retryResp.ID != firstID {
		t.Fatalf("sequential retry batch_id = %q, want %q", retryResp.ID, firstID)
	}
	if got := upstreamCalls.Load(); got != 2 {
		t.Fatalf("upstream calls after sequential retry = %d, want 2", got)
	}

	// 3. Reusing the same key with a different payload returns 422 idempotency_key_reused.
	differentBody := map[string]any{
		"max_concurrency": 1,
		"requests": []map[string]any{
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "different"}}},
		},
	}
	wReused := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, differentBody, "Idempotency-Key", "caller-idem-key-1")
	if wReused.Code != http.StatusUnprocessableEntity {
		t.Fatalf("reused key different body status = %d, want 422; body=%s", wReused.Code, wReused.Body.String())
	}

	// 4. Caller-scoped isolation: a different key in the same org or another org with the same
	// Idempotency-Key gets its own isolated batch_id.
	for _, other := range []struct {
		name string
		raw  string
	}{
		{"same-org-other-key", rawA2},
		{"other-org-key", rawB1},
	} {
		wOther := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", other.raw, body1, "Idempotency-Key", "caller-idem-key-1")
		if wOther.Code != http.StatusAccepted {
			t.Fatalf("%s submit status = %d, want 202; body=%s", other.name, wOther.Code, wOther.Body.String())
		}
		var resp struct {
			ID string `json:"batch_id"`
		}
		_ = json.Unmarshal(wOther.Body.Bytes(), &resp)
		if resp.ID == "" || resp.ID == firstID {
			t.Fatalf("%s got batch_id %q, want distinct batch_id from %q", other.name, resp.ID, firstID)
		}
	}

	// 5. Malformed Idempotency-Key is rejected with 400.
	for _, bad := range []string{strings.Repeat("x", batch.IdempotencyKeyMaxLen+1), "bad\tkey"} {
		wBad := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, body1, "Idempotency-Key", bad)
		if wBad.Code != http.StatusBadRequest {
			t.Fatalf("malformed key %q status = %d, want 400; body=%s", bad, wBad.Code, wBad.Body.String())
		}
	}
}
