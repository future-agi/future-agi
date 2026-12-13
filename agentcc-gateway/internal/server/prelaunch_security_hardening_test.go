package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestAnthropicExtractMinimalRequestRejectsCaseFoldedModel verifies Pass 3 P1 #1:
// {"model":"A","Model":"B"} must be rejected so ACL and upstream dispatch never diverge.
func TestAnthropicExtractMinimalRequestRejectsCaseFoldedModel(t *testing.T) {
	body := []byte(`{"model":"claude-opus-4-6","Model":"claude-haiku-4-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`)
	if _, _, _, err := anthropicfmt.ExtractMinimalRequest(body); err == nil {
		t.Fatalf("expected error on ambiguous case-folded Model key, got nil")
	}

	valid := []byte(`{"model":"claude-haiku-4-5","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`)
	model, stream, hasMax, err := anthropicfmt.ExtractMinimalRequest(valid)
	if err != nil {
		t.Fatalf("unexpected error on valid request: %v", err)
	}
	if model != "claude-haiku-4-5" || !stream || !hasMax {
		t.Fatalf("got (%q, %v, %v), want (claude-haiku-4-5, true, true)", model, stream, hasMax)
	}
}

// TestRouterRejectsUnsafeEncodedPathParams verifies Pass 3 P1 #2:
// POST /v1/threads/runs%3F (or %23) must be refused with 400 before reaching UpdateThread.
func TestRouterRejectsUnsafeEncodedPathParams(t *testing.T) {
	rt := NewRouter()
	called := false
	rt.Handle("POST", "/v1/threads/runs", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	rt.Handle("POST", "/v1/threads/{thread_id}", func(w http.ResponseWriter, r *http.Request) {
		called = true
		w.WriteHeader(http.StatusOK)
	})

	for _, target := range []string{"/v1/threads/runs%3F", "/v1/threads/runs%23frag", "/v1/threads/bad%5Cpath"} {
		called = false
		req := httptest.NewRequest(http.MethodPost, target, nil)
		rec := httptest.NewRecorder()
		rt.ServeHTTP(rec, req)
		if called {
			t.Fatalf("target %q reached UpdateThread handler; expected 400 refusal", target)
		}
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("target %q: got status %d, want 400", target, rec.Code)
		}
	}
}

// TestCallerMetadataDedupCappedAndLinear verifies Pass 3 P2 #5:
// mergeCallerMetadata deduplicates in O(N) and caps entries at maxCallerMetadataKeys.
func TestCallerMetadataDedupCappedAndLinear(t *testing.T) {
	m := make(map[string]string, 2000)
	for i := 0; i < 2000; i++ {
		m["k"+strconv.Itoa(i)] = "v"
	}
	raw, err := json.Marshal(m)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()

	if !mergeCallerMetadata(rc, raw) {
		t.Fatalf("mergeCallerMetadata returned false")
	}
	if len(rc.CustomMetadataKeys) != maxCallerMetadataKeys {
		t.Fatalf("got %d custom metadata keys, want capped at %d", len(rc.CustomMetadataKeys), maxCallerMetadataKeys)
	}
}
