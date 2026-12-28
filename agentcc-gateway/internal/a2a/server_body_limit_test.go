package a2a

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestHandleMessageRejectsOversizedBody(t *testing.T) {
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(nil), WithMaxBodySize(64))
	defer s.Close()

	body := `{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"` + strings.Repeat("a", 80) + `"}]}}}`
	req := httptest.NewRequest(http.MethodPost, "/a2a", strings.NewReader(body))
	w := httptest.NewRecorder()
	s.HandleMessage(w, req)

	if w.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d, want %d; body = %s", w.Code, http.StatusRequestEntityTooLarge, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "exceeds maximum size of 64 bytes") {
		t.Errorf("body = %q, want size limit message", w.Body.String())
	}
}

func TestHandleMessageAcceptsBodyWithinLimit(t *testing.T) {
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(nil), WithMaxBodySize(512))
	defer s.Close()

	body := `{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"hello"}]}}}`
	req := httptest.NewRequest(http.MethodPost, "/a2a", strings.NewReader(body))
	w := httptest.NewRecorder()
	s.HandleMessage(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body = %s", w.Code, http.StatusOK, w.Body.String())
	}
}

func TestHandleMessageRejectsTooManyPartsEntries(t *testing.T) {
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(nil))
	defer s.Close()

	budget := middleware.NewBodyBudget(1<<20, 1<<20, 1<<20, 4)
	handler := budget.Limit(time.Second)(http.HandlerFunc(s.HandleMessage))

	// With a 1 MiB budget (mostOfOneRequest = 1.25 MiB = 1,310,720 bytes ->
	// 6,553,600 bytes planned memory at plannedPerByte=5), 12,000 empty part
	// objects at 595 bytes each need 7,140,000 bytes (1,428,000 > 1,310,720),
	// cleanly triggering 413 too_many_entries.
	const n = 12_000
	parts := strings.Repeat(`{},`, n-1) + `{}`
	body := `{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","parts":[` + parts + `]}}}`
	req := httptest.NewRequest(http.MethodPost, "/a2a", strings.NewReader(body))
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)

	if w.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d, want %d; body = %s", w.Code, http.StatusRequestEntityTooLarge, w.Body.String())
	}
	var refusal models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &refusal); err != nil {
		t.Fatalf("unmarshal refusal %q: %v", w.Body.String(), err)
	}
	if refusal.Error.Code != "too_many_entries" {
		t.Errorf("error.code = %q, want too_many_entries (body = %s)", refusal.Error.Code, w.Body.String())
	}
	if !strings.Contains(refusal.Error.Message, `"parts"`) {
		t.Errorf("error.message = %q, want parts list name", refusal.Error.Message)
	}
}
