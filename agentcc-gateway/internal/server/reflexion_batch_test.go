package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Batch, async, scheduled and A2A callers never set EndpointType themselves,
// but AcquireRequestContext defaults it to "chat", so the engine runs response
// repair for them when a reflect rule applies. This pins that path through the
// batch processor: the rejected candidate is retried with feedback, and the
// batch result carries only the passing answer.
func TestReflexionBatchSubRequestRepairsResponse(t *testing.T) {
	u := &reflectionUpstream{blocked: 1}
	upstream := httptest.NewServer(http.HandlerFunc(u.serve))
	defer upstream.Close()
	g := &reflectionCheck{name: "output", stage: guardrails.StagePost}
	s := createTestServerWithPlugins(t, upstream.URL, reflectionPlugin(g, reflectionPolicy(), "block", "post"))

	content, _ := json.Marshal("original prompt")
	b := s.batchProcessor.Submit([]*models.ChatCompletionRequest{{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: content}},
	}}, 1)
	deadline := time.Now().Add(10 * time.Second)
	for b.GetStatus() != "completed" {
		if time.Now().After(deadline) {
			t.Fatalf("batch still %q", b.GetStatus())
		}
		time.Sleep(10 * time.Millisecond)
	}

	calls := u.calls()
	if len(calls) != 2 {
		t.Fatalf("upstream calls=%d, want the rejected candidate and one repair", len(calls))
	}
	if len(calls[1].Messages) <= len(calls[0].Messages) {
		t.Fatalf("repair request carried no feedback: %d messages", len(calls[1].Messages))
	}
	got, _ := s.batchProcessor.Get(b.ID)
	r := got.Results[0]
	if r.Status != "success" || r.Response == nil || len(r.Response.Choices) != 1 {
		t.Fatalf("batch result=%+v", r)
	}
	answer := string(r.Response.Choices[0].Message.Content)
	if !strings.Contains(answer, "accepted answer") || strings.Contains(answer, "rejected") {
		t.Fatalf("batch returned %s, want only the passing answer", answer)
	}
}
