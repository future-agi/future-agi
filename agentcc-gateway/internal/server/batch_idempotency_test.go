package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func postBatch(t *testing.T, s *Server, key, body string) (int, map[string]interface{}) {
	t.Helper()
	if len(s.cfg.Admin.Token) < 32 {
		prepareBatch733(t, s)
	}
	r := httptest.NewRequest("POST", "/-/batches", strings.NewReader(body))
	r.RemoteAddr = "192.0.2.10:1234"
	signBatch733(s, r, body)
	if key != "" {
		r.Header.Set(batchIdempotencyKeyHeader, key)
	}
	w := httptest.NewRecorder()
	s.submitBatchHandler(w, r)
	var out map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatalf("the response is not JSON: %v", err)
	}
	return w.Code, out
}

// A resubmit with the same Idempotency-Key answers with the batch submitted
// first and sends nothing upstream again; the same key with another body is
// refused with 422, and a malformed key with 400.
func TestBatchSubmitWithTheSameIdempotencyKeyReturnsTheSameBatch(t *testing.T) {
	s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
	var mu sync.Mutex
	calls := map[string]int{} // item request id -> upstream calls
	proc := batch.NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		mu.Lock()
		calls[batch.ItemRequestID(ctx)]++
		mu.Unlock()
		return &models.ChatCompletionResponse{Model: req.Model}, nil, nil
	}, batch.WithKeyStore(s.keyStore, true))
	t.Cleanup(proc.Stop)
	s.batchProcessor = proc

	const body = `{"requests":[{"model":"m0"},{"model":"m1"}],"max_concurrency":2}`
	code, first := postBatch(t, s, "order-1", body)
	id, _ := first["batch_id"].(string)
	if code != http.StatusAccepted || !strings.HasPrefix(id, "batch-") {
		t.Fatalf("first submit = %d %v", code, first)
	}
	code, again := postBatch(t, s, "order-1", body)
	if code != http.StatusAccepted || again["batch_id"] != id {
		t.Fatalf("resubmit = %d %v; want 202 with batch_id %s", code, again, id)
	}

	deadline := time.Now().Add(10 * time.Second)
	for {
		b, err := proc.Lookup(context.Background(), delegated733Org, id)
		if err == nil && b.GetCompletedAt() != nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the batch never finished")
		}
		time.Sleep(10 * time.Millisecond)
	}
	mu.Lock()
	if len(calls) != 2 || calls[id+"-item-0"] != 1 || calls[id+"-item-1"] != 1 {
		t.Fatalf("upstream calls by request id = %v; want one per item of %s", calls, id)
	}
	mu.Unlock()

	code, reused := postBatch(t, s, "order-1", `{"requests":[{"model":"other"}]}`)
	if code != http.StatusUnprocessableEntity || reused["batch_id"] != nil {
		t.Fatalf("the same key with another body = %d %v; want 422 and no batch", code, reused)
	}
	for _, bad := range []string{strings.Repeat("k", batch.IdempotencyKeyMaxLen+1), "key\twith-tab"} {
		if code, out := postBatch(t, s, bad, body); code != http.StatusBadRequest {
			t.Fatalf("a malformed key = %d %v; want 400", code, out)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if len(calls) != 2 {
		t.Fatalf("the refused submits sent %d more items upstream", len(calls)-2)
	}
}

// A key follows the rule that its refusal states: printable ASCII of at most
// batch.IdempotencyKeyMaxLen characters.
func TestBatchSubmitTakesAnyPrintableIdempotencyKey(t *testing.T) {
	s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
	proc := batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		return &models.ChatCompletionResponse{Model: req.Model}, nil, nil
	}, batch.WithKeyStore(s.keyStore, true))
	t.Cleanup(proc.Stop)
	s.batchProcessor = proc
	for _, key := range []string{"nightly/2026-12-22 run", strings.Repeat("k", batch.IdempotencyKeyMaxLen)} {
		if code, out := postBatch(t, s, key, `{"requests":[{"model":"m0"}]}`); code != http.StatusAccepted {
			t.Errorf("key %q = %d %v; want 202", key, code, out)
		}
	}
}
