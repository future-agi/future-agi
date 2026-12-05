package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The batch id alone opens nothing: a read or cancel must come with the owner the
// batch was submitted for, and any other owner is answered "not found", the same
// as an unknown batch, with the batch left as it was.
func TestBatchRoutesCheckTheOwner(t *testing.T) {
	s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)

	call := func(owner, method, path, body string, handler func(http.ResponseWriter, *http.Request)) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, path, strings.NewReader(body))
		r.RemoteAddr = "192.0.2.10:1234"
		r.Header.Set("Authorization", "Bearer synthetic-network-admin")
		if owner != "" {
			r.Header.Set(batchOwnerHeader, owner)
		}
		w := httptest.NewRecorder()
		handler(w, r)
		return w
	}

	// A submit that names no owner is refused: the batch would be readable by any
	// caller that also names none.
	submitBody := `{"requests":[{"model":"no-such-model","messages":[{"role":"user","content":"hi"}]}],"max_concurrency":1}`
	if w := call("", "POST", "/-/batches", submitBody, s.submitBatchHandler); w.Code != http.StatusBadRequest {
		t.Fatalf("submit with no owner: status %d, want 400: %s", w.Code, w.Body.String())
	}

	w := call("org-a", "POST", "/-/batches", submitBody, s.submitBatchHandler)
	if w.Code != http.StatusAccepted {
		t.Fatalf("submit: status %d: %s", w.Code, w.Body.String())
	}
	var submitted struct {
		BatchID string `json:"batch_id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &submitted); err != nil || submitted.BatchID == "" {
		t.Fatalf("submit body = %s, %v", w.Body.String(), err)
	}
	getPath := "/-/batches/" + submitted.BatchID + "?batch_id=" + submitted.BatchID
	cancelPath := "/-/batches/" + submitted.BatchID + "/cancel?batch_id=" + submitted.BatchID

	for _, owner := range []string{"org-b", ""} {
		if w := call(owner, "GET", getPath, "", s.getBatchHandler); w.Code != http.StatusNotFound {
			t.Errorf("get as %q: status %d, want 404: %s", owner, w.Code, w.Body.String())
		}
		if w := call(owner, "POST", cancelPath, "", s.cancelBatchHandler); w.Code != http.StatusNotFound {
			t.Errorf("cancel as %q: status %d, want 404: %s", owner, w.Code, w.Body.String())
		}
	}
	// An unknown batch looks the same to a foreign caller.
	unknown := call("org-b", "GET", "/-/batches/batch-unknown?batch_id=batch-unknown", "", s.getBatchHandler)
	foreign := call("org-b", "GET", getPath, "", s.getBatchHandler)
	if unknown.Code != foreign.Code || unknown.Body.String() != foreign.Body.String() {
		t.Errorf("a foreign batch answers %d %s, an unknown one %d %s; they must be identical", foreign.Code, foreign.Body.String(), unknown.Code, unknown.Body.String())
	}

	// The owner still reads it, and the foreign cancel did not cancel it.
	w = call("org-a", "GET", getPath, "", s.getBatchHandler)
	if w.Code != http.StatusOK {
		t.Fatalf("get as the owner: status %d: %s", w.Code, w.Body.String())
	}
	var got struct {
		Status string `json:"status"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil || got.Status == "cancelled" {
		t.Fatalf("batch status after the foreign cancel = %q (%v), want it untouched", got.Status, err)
	}
	if w := call("org-a", "POST", cancelPath, "", s.cancelBatchHandler); w.Code != http.StatusOK {
		t.Errorf("cancel as the owner: status %d: %s", w.Code, w.Body.String())
	}
}
