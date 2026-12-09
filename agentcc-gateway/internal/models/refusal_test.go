package models

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// An error with no Refusal is written exactly as before: no cause, next or
// refusal field appears.
func TestWriteErrorWithoutRefusalKeepsLegacyBody(t *testing.T) {
	w := httptest.NewRecorder()
	WriteError(w, &APIError{Status: http.StatusTooManyRequests, Type: ErrTypeRateLimit, Code: "budget_exceeded", Message: "over"})
	const want = `{"error":{"message":"over","type":"rate_limit_error","param":null,"code":"budget_exceeded"}}` + "\n"
	if got := w.Body.String(); got != want {
		t.Fatalf("body = %s, want %s", got, want)
	}
}

// A refusal adds cause, next and refusal after the legacy fields, which keep
// their values, and URL credentials in its cause and next are redacted like
// the message's.
func TestWriteErrorRefusalAddsEnvelope(t *testing.T) {
	w := httptest.NewRecorder()
	WriteError(w, &APIError{
		Status: http.StatusTooManyRequests, Type: ErrTypeRateLimit, Code: "org_budget_exceeded", Message: "over",
		Refusal: &Refusal{Kind: RefusalKindLimit, Code: "GATEWAY_BUDGET_EXHAUSTED", Retryable: true, ResetsAt: "2026-12-01T00:00:00Z"},
		Cause:   "refused at https://user:" + liveKey + "@host/v1",
		Next:    "retry https://user:" + liveKey + "@host/v1",
	})
	body := w.Body.String()
	if !strings.HasPrefix(body, `{"error":{"message":"over","type":"rate_limit_error","param":null,"code":"org_budget_exceeded",`) {
		t.Errorf("legacy fields changed: %s", body)
	}
	if strings.Contains(body, liveKey) {
		t.Errorf("cause or next carries a credential: %s", body)
	}
	var got struct {
		Error struct {
			Cause, Next string
			Refusal     map[string]any
		}
	}
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.Error.Cause == "" || got.Error.Next == "" {
		t.Errorf("cause %q, next %q: want both", got.Error.Cause, got.Error.Next)
	}
	r := got.Error.Refusal
	if r["kind"] != "limit" || r["code"] != "GATEWAY_BUDGET_EXHAUSTED" || r["retryable"] != true || r["resets_at"] != "2026-12-01T00:00:00Z" {
		t.Errorf("refusal = %v", r)
	}
}
