package requestview

import (
	"context"
	"encoding/json"
	"reflect"
	"testing"
)

// A Responses mcp_approval_response item's free-text reason is read as a user
// message and rewritten back to the item's reason field on ApplyChecks.
func TestResponses_MCPApprovalResponseReason(t *testing.T) {
	body := `{"model":"gpt-x","input":[{"type":"mcp_approval_response","approval_request_id":"mcpr_1","approve":true,"reason":"approved for 555-1234"}]}`
	v := Responses([]byte(body))
	got := shape(t, readOK(t, v))
	want := []string{"user: approved for 555-1234"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("chat shape\n got %q\nwant %q", got, want)
	}
	if err := rewrite(t, v, map[int]string{0: "approved for [REDACTED]"}); err != nil {
		t.Fatalf("ApplyChecks: %v", err)
	}
	var parsed struct {
		Input []struct {
			Type              string `json:"type"`
			ApprovalRequestID string `json:"approval_request_id"`
			Approve           bool   `json:"approve"`
			Reason            string `json:"reason"`
		} `json:"input"`
	}
	if err := json.Unmarshal(v.Body(), &parsed); err != nil {
		t.Fatalf("unmarshal body: %v", err)
	}
	if len(parsed.Input) != 1 || parsed.Input[0].Reason != "approved for [REDACTED]" || !parsed.Input[0].Approve || parsed.Input[0].ApprovalRequestID != "mcpr_1" {
		t.Fatalf("rewritten input = %+v", parsed.Input)
	}
}

func TestResponses_MCPApprovalResponseReasonEdgeCases(t *testing.T) {
	t.Run("absent_or_empty_reason", func(t *testing.T) {
		for _, body := range []string{
			`{"model":"gpt-x","input":[{"type":"mcp_approval_response","approval_request_id":"mcpr_1","approve":true}]}`,
			`{"model":"gpt-x","input":[{"type":"mcp_approval_response","approval_request_id":"mcpr_1","approve":false,"reason":""}]}`,
		} {
			got := shape(t, readOK(t, Responses([]byte(body))))
			if len(got) != 0 {
				t.Fatalf("body %s: got %q, want empty", body, got)
			}
		}
	})

	t.Run("non_string_reason_rejected", func(t *testing.T) {
		v := Responses([]byte(`{"model":"gpt-x","input":[{"type":"mcp_approval_response","approval_request_id":"mcpr_1","approve":true,"reason":123}]}`))
		if req, reason := v.ChatRequest(context.Background()); req != nil || reason == "" {
			t.Fatalf("expected unread error for non-string reason, got req=%v reason=%q", req, reason)
		}
	})
}
