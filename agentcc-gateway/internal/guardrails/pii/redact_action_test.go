package pii

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestPIIGuardrail_ActionRedactWithoutConfigRemediation(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	if g.MutatesInput() {
		t.Fatal("default PII guardrail without remediation config must report MutatesInput() == false")
	}

	input := makeInput("Email alice@example.com for help")
	input.Action = guardrails.ActionRedact
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected email detection")
	}

	var got string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &got); err != nil {
		t.Fatal(err)
	}
	if got != "Email [REDACTED:email] for help" {
		t.Fatalf("content = %q, want redacted email", got)
	}

	encoded, _ := json.Marshal(r)
	if strings.Contains(string(encoded), "alice@example.com") {
		t.Fatalf("report leaked raw email under ActionRedact: %s", encoded)
	}

	// Block/Warn/Log without remediation config remain non-mutating.
	for _, action := range []guardrails.Action{guardrails.ActionBlock, guardrails.ActionWarn, guardrails.ActionLog} {
		in := makeInput("Email alice@example.com for help")
		in.Action = action
		g.Check(context.Background(), in)
		var unchanged string
		if err := json.Unmarshal(in.Request.Messages[0].Content, &unchanged); err != nil {
			t.Fatal(err)
		}
		if unchanged != "Email alice@example.com for help" {
			t.Fatalf("action=%v unexpectedly mutated content to %q", action, unchanged)
		}
	}
}

func TestPIIGuardrail_OverlappingSpansAndMultipartPreservation(t *testing.T) {
	raw, _ := json.Marshal([]map[string]interface{}{
		{"type": "text", "text": "Connect https://alice@example.com:pass@db.example.com"},
		{"type": "image_url", "image_url": map[string]string{"url": "https://example.invalid/a.png"}},
	})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
		Action: guardrails.ActionRedact,
	}

	g := New(map[string]interface{}{"entities": []interface{}{"url_credentials", "email"}})
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected overlapping PII detection")
	}

	var parts []map[string]interface{}
	if err := json.Unmarshal(input.Request.Messages[0].Content, &parts); err != nil {
		t.Fatalf("multipart lost: %v", err)
	}
	if len(parts) != 2 || parts[1]["type"] != "image_url" {
		t.Fatalf("unexpected multipart parts: %+v", parts)
	}
	textPart, _ := parts[0]["text"].(string)
	if textPart != "Connect [REDACTED:url_credentials]" {
		t.Fatalf("overlapping PII text = %q, want %q", textPart, "Connect [REDACTED:url_credentials]")
	}
}

func TestPIIGuardrail_StagePostDoesNotMutateRequestMessages(t *testing.T) {
	for _, cfg := range []map[string]interface{}{
		{"entities": []interface{}{"email"}},
		{"entities": []interface{}{"email"}, "remediation": "redact"},
	} {
		g := New(cfg)
		reqRaw, _ := json.Marshal("Email alice@example.com for help")
		respRaw, _ := json.Marshal("Reply to bob@example.com")
		input := &guardrails.CheckInput{
			Request: &models.ChatCompletionRequest{
				Model:    "gpt-4o",
				Messages: []models.Message{{Role: "user", Content: reqRaw}},
			},
			Response: &models.ChatCompletionResponse{
				Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: respRaw}}},
			},
			Action: guardrails.ActionRedact,
		}
		r := g.Check(context.Background(), input)
		if r.Pass {
			t.Fatal("expected post-stage PII detection")
		}
		var gotReq string
		if err := json.Unmarshal(input.Request.Messages[0].Content, &gotReq); err != nil {
			t.Fatal(err)
		}
		if gotReq != "Email alice@example.com for help" {
			t.Fatalf("post-stage mutated request message to %q", gotReq)
		}
	}
}
