package secrets

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestSecretsGuardrail_ImplementsInputRemediator(t *testing.T) {
	defaultG := New(nil)
	var rem guardrails.InputRemediator = defaultG
	if rem.MutatesInput() {
		t.Fatal("default secrets guardrail must not mutate input without remediation config")
	}

	for _, mode := range []string{"redact", "mask", "hash"} {
		g := New(map[string]interface{}{"remediation": mode})
		if !g.MutatesInput() {
			t.Errorf("remediation=%q must report MutatesInput() == true", mode)
		}
	}

	blockG := New(map[string]interface{}{"remediation": "block"})
	if blockG.MutatesInput() {
		t.Fatal("remediation=block must report MutatesInput() == false")
	}
}

func TestSecretsGuardrail_MatchSpansWithoutMutationForBlockWarnLog(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	prompt := "Deploy with " + token + " now"
	wantStart := strings.Index(prompt, token)
	wantEnd := wantStart + len(token)

	g := New(map[string]interface{}{"types": []interface{}{"openai_key"}})
	for _, action := range []guardrails.Action{guardrails.ActionBlock, guardrails.ActionWarn, guardrails.ActionLog} {
		input := makeInput(prompt)
		input.Action = action
		r := g.Check(context.Background(), input)
		if r.Pass {
			t.Fatalf("action=%v: expected secret detection", action)
		}

		// Block/Warn/Log must not mutate the request content.
		var gotContent string
		if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
			t.Fatal(err)
		}
		if gotContent != prompt {
			t.Fatalf("action=%v: content mutated to %q, want %q", action, gotContent, prompt)
		}

		detections := r.Details["detections"].([]interface{})
		if len(detections) != 1 {
			t.Fatalf("action=%v: got %d detections, want 1", action, len(detections))
		}
		det := detections[0].(map[string]interface{})
		if det["start"] != wantStart || det["end"] != wantEnd {
			t.Errorf("action=%v: span = [%v, %v), want [%d, %d)", action, det["start"], det["end"], wantStart, wantEnd)
		}
		encoded, _ := json.Marshal(r)
		if strings.Contains(string(encoded), token) {
			t.Fatalf("action=%v: report leaked raw secret", action)
		}
	}
}

func TestSecretsGuardrail_ActionRedactReplacesSpansAndHidesRawValue(t *testing.T) {
	openaiTok := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	awsTok := "AKIA" + strings.Repeat("0A1B", 4)
	ghTok := "ghp_" + strings.Repeat("Synthetic9", 4)
	prompt := "Keys: " + awsTok + ", " + openaiTok + ", and " + ghTok

	g := New(map[string]interface{}{
		"types": []interface{}{"aws_access_key", "openai_key", "github_token"},
	})
	input := makeInput(prompt)
	input.Action = guardrails.ActionRedact

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected secret detection")
	}

	var gotContent string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
		t.Fatal(err)
	}
	wantContent := "Keys: [REDACTED:aws_access_key], [REDACTED:openai_key], and [REDACTED:github_token]"
	if gotContent != wantContent {
		t.Fatalf("redacted content = %q, want %q", gotContent, wantContent)
	}

	encoded, _ := json.Marshal(r)
	for _, raw := range []string{openaiTok, awsTok, ghTok} {
		if strings.Contains(gotContent, raw) {
			t.Errorf("redacted prompt still contains raw secret %q", raw)
		}
		if strings.Contains(string(encoded), raw) {
			t.Errorf("report leaked raw secret %q", raw)
		}
	}
}

func TestSecretsGuardrail_ConfigRemediationModes(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	cases := []struct {
		mode       string
		wantSubstr string
	}{
		{"redact", "[REDACTED:openai_key]"},
		{"mask", "***"},
		{"hash", "[SHA:"},
	}
	for _, tc := range cases {
		t.Run(tc.mode, func(t *testing.T) {
			g := New(map[string]interface{}{
				"types":       []interface{}{"openai_key"},
				"remediation": tc.mode,
			})
			input := makeInput("Token: " + token)
			r := g.Check(context.Background(), input)
			if r.Pass {
				t.Fatal("expected detection")
			}
			var gotContent string
			if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
				t.Fatal(err)
			}
			if !strings.Contains(gotContent, tc.wantSubstr) || strings.Contains(gotContent, token) {
				t.Fatalf("mode=%s: content=%q, want substring %q without raw token", tc.mode, gotContent, tc.wantSubstr)
			}
			encoded, _ := json.Marshal(r)
			if strings.Contains(string(encoded), token) {
				t.Fatalf("mode=%s: report leaked raw token", tc.mode)
			}
		})
	}
}

func TestSecretsGuardrail_OverlappingDetectorsNoPanicOrPartialLeak(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	prompt := "config secret=" + token + " done"
	g := New(map[string]interface{}{
		"types": []interface{}{"password_assign", "openai_key"},
	})
	input := makeInput(prompt)
	input.Action = guardrails.ActionRedact

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected overlapping secret detection")
	}

	var gotContent string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(gotContent, token) || strings.Contains(gotContent, "Synthetic9") {
		t.Fatalf("overlapping secret partially survived: %q", gotContent)
	}
	if gotContent != "config [REDACTED:password_assign] done" {
		t.Fatalf("got %q, want %q", gotContent, "config [REDACTED:password_assign] done")
	}
}

func TestSecretsGuardrail_MultipartRedactionPreservesNonTextParts(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	raw, err := json.Marshal([]map[string]interface{}{
		{"type": "text", "text": "Use " + token},
		{"type": "image_url", "image_url": map[string]string{"url": "https://example.invalid/pic.png"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
		Action: guardrails.ActionRedact,
	}

	g := New(map[string]interface{}{"types": []interface{}{"openai_key"}})
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected detection")
	}

	var parts []map[string]interface{}
	if err := json.Unmarshal(input.Request.Messages[0].Content, &parts); err != nil {
		t.Fatalf("multipart structure lost: %v (%s)", err, input.Request.Messages[0].Content)
	}
	if len(parts) != 2 {
		t.Fatalf("got %d parts, want 2", len(parts))
	}
	if parts[0]["text"] != "Use [REDACTED:openai_key]" {
		t.Fatalf("text part = %v, want redacted text", parts[0]["text"])
	}
	if parts[1]["type"] != "image_url" {
		t.Fatalf("non-text part lost: %+v", parts[1])
	}
}

func TestSecretsGuardrail_ResponseNotMutatedByActionRedact(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	raw, _ := json.Marshal("Reply with " + token)
	input := &guardrails.CheckInput{
		Response: &models.ChatCompletionResponse{
			Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: raw}}},
		},
		Action: guardrails.ActionRedact,
	}

	g := New(map[string]interface{}{"types": []interface{}{"openai_key"}})
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected detection")
	}
	if string(input.Response.Choices[0].Message.Content) != string(raw) {
		t.Fatalf("output stage must not be mutated: got %s, want %s", input.Response.Choices[0].Message.Content, raw)
	}

	// Post-stage checks also receive the original request alongside the reply.
	input.Request = makeInput("Summarize the message").Request
	for _, tc := range []struct {
		name   string
		action guardrails.Action
	}{
		{"redact", guardrails.ActionRedact},
		{"configured_mask", guardrails.ActionBlock},
	} {
		t.Run(tc.name, func(t *testing.T) {
			action := tc.action
			input.Action = action
			check := g
			if action == guardrails.ActionBlock {
				check = New(map[string]interface{}{"remediation": "mask"})
			}
			result := check.Check(context.Background(), input)
			if result.Pass || result.Score <= 0 {
				t.Fatal("expected a response match when the request is also present")
			}
			if string(input.Response.Choices[0].Message.Content) != string(raw) {
				t.Fatal("post-stage scan changed the response")
			}
		})
	}
}
