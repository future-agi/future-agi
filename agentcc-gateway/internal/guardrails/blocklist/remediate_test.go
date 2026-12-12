package blocklist

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBlocklistGuardrail_PostStageScansResponseWithoutRewriting(t *testing.T) {
	for _, tc := range []struct {
		name   string
		action guardrails.Action
	}{
		{"redact", guardrails.ActionRedact},
		{"configured_mask", guardrails.ActionBlock},
	} {
		t.Run(tc.name, func(t *testing.T) {
			action := tc.action
			cfg := map[string]interface{}{"words": []interface{}{"bluebird"}}
			if action == guardrails.ActionBlock {
				cfg["remediation"] = "mask"
			}
			g := New(cfg)
			input := makeInput("Describe the garden")
			input.Action = action
			reply := `"A bluebird landed nearby"`
			input.Response = &models.ChatCompletionResponse{
				Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(reply)}}},
			}
			if result := g.Check(context.Background(), input); result.Pass || result.Score <= 0 {
				t.Fatal("expected the response to match")
			}
			if string(input.Response.Choices[0].Message.Content) != reply {
				t.Fatal("post-stage scan changed the response")
			}
			input.Request = makeInput("Describe the bluebird").Request
			g.Check(context.Background(), input)
			if string(input.Request.Messages[0].Content) != `"Describe the bluebird"` {
				t.Fatal("post-stage scan changed the sent request")
			}
		})
	}
}

func TestBlocklistGuardrail_ImplementsInputRemediator(t *testing.T) {
	defaultG := New(map[string]interface{}{"words": []interface{}{"forbidden"}})
	var rem guardrails.InputRemediator = defaultG
	if rem.MutatesInput() {
		t.Fatal("default blocklist guardrail must not mutate input without remediation config")
	}

	for _, mode := range []string{"redact", "mask", "hash"} {
		g := New(map[string]interface{}{
			"words":       []interface{}{"forbidden"},
			"remediation": mode,
		})
		if !g.MutatesInput() {
			t.Errorf("remediation=%q must report MutatesInput() == true", mode)
		}
	}
}

func TestBlocklistGuardrail_CustomRegexMatchSpansAndBlockWarnLogUnchanged(t *testing.T) {
	secretVal := "CUST-482910"
	prompt := "Customer account " + secretVal + " requested access"
	wantStart := strings.Index(prompt, secretVal)
	wantEnd := wantStart + len(secretVal)

	g := New(map[string]interface{}{
		"patterns": []interface{}{`CUST-[0-9]{6}`},
	})
	if err := g.ValidateConfig(); err != nil {
		t.Fatalf("valid custom regex config rejected: %v", err)
	}

	for _, action := range []guardrails.Action{guardrails.ActionBlock, guardrails.ActionWarn, guardrails.ActionLog} {
		input := makeInput(prompt)
		input.Action = action
		r := g.Check(context.Background(), input)
		if r.Pass {
			t.Fatalf("action=%v: expected custom regex match", action)
		}

		var gotContent string
		if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
			t.Fatal(err)
		}
		if gotContent != prompt {
			t.Fatalf("action=%v: content mutated to %q, want %q", action, gotContent, prompt)
		}

		spans := r.Details["spans"].([]interface{})
		if len(spans) != 1 {
			t.Fatalf("action=%v: got %d spans, want 1", action, len(spans))
		}
		sp := spans[0].(map[string]interface{})
		if sp["start"] != wantStart || sp["end"] != wantEnd {
			t.Errorf("action=%v: span = [%v, %v), want [%d, %d)", action, sp["start"], sp["end"], wantStart, wantEnd)
		}
		encoded, _ := json.Marshal(r)
		if strings.Contains(string(encoded), secretVal) {
			t.Fatalf("action=%v: report leaked raw matched value", action)
		}
	}
}

func TestBlocklistGuardrail_CustomRegexActionRedactReplacesSpans(t *testing.T) {
	firstVal := "CUST-482910"
	secondVal := "CUST-991122"
	projVal := "PROJ-7744"
	prompt := "Accounts " + firstVal + ", " + secondVal + " on " + projVal

	g := New(map[string]interface{}{
		"patterns":    []interface{}{`CUST-[0-9]{6}`, `PROJ-[0-9]{4}`},
		"max_matches": 2,
	})
	input := makeInput(prompt)
	input.Action = guardrails.ActionRedact

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected match")
	}
	if r.Score != 1.0 {
		t.Errorf("score = %f, want 1.0", r.Score)
	}

	var gotContent string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
		t.Fatal(err)
	}
	wantContent := "Accounts [REDACTED:blocklist], [REDACTED:blocklist] on [REDACTED:blocklist]"
	if gotContent != wantContent {
		t.Fatalf("redacted content = %q, want %q", gotContent, wantContent)
	}

	encoded, _ := json.Marshal(r)
	for _, raw := range []string{firstVal, secondVal, projVal} {
		if strings.Contains(gotContent, raw) {
			t.Errorf("redacted prompt still contains %q", raw)
		}
		if strings.Contains(string(encoded), raw) {
			t.Errorf("report leaked raw value %q: %s", raw, encoded)
		}
	}
	spans := r.Details["spans"].([]interface{})
	if len(spans) != 3 {
		t.Fatalf("got %d spans, want 3", len(spans))
	}
}

func TestBlocklistGuardrail_OverlappingAndUnicodeSpansNoPanic(t *testing.T) {
	// Lead with U+0130 ('İ'), whose lowercase form changes byte length, to verify
	// span offsets are computed directly on the original text.
	prompt := "İnfo secret-token-999 and CUST-123456"
	g := New(map[string]interface{}{
		"words":    []interface{}{"secret", "secret-token"},
		"patterns": []interface{}{`secret-token-[0-9]+`, `CUST-[0-9]{6}`},
	})
	input := makeInput(prompt)
	input.Action = guardrails.ActionRedact

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected match")
	}

	var gotContent string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &gotContent); err != nil {
		t.Fatal(err)
	}
	want := "İnfo [REDACTED:blocklist] and [REDACTED:blocklist]"
	if gotContent != want {
		t.Fatalf("got %q, want %q", gotContent, want)
	}
	encoded, _ := json.Marshal(r)
	for _, raw := range []string{"secret-token-999", "CUST-123456"} {
		if strings.Contains(string(encoded), raw) {
			t.Fatalf("report leaked raw value %q: %s", raw, encoded)
		}
	}
}

func TestBlocklistGuardrail_ConfigRemediationModesAndMultipart(t *testing.T) {
	raw, _ := json.Marshal([]map[string]interface{}{
		{"type": "text", "text": "Account CUST-482910"},
		{"type": "image_url", "image_url": map[string]string{"url": "https://example.invalid/a.png"}},
	})
	g := New(map[string]interface{}{
		"patterns":    []interface{}{`CUST-[0-9]{6}`},
		"remediation": "mask",
	})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
	}

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected match")
	}

	var parts []map[string]interface{}
	if err := json.Unmarshal(input.Request.Messages[0].Content, &parts); err != nil {
		t.Fatalf("multipart lost: %v", err)
	}
	if len(parts) != 2 || parts[0]["text"] != "Account ***" || parts[1]["type"] != "image_url" {
		t.Fatalf("unexpected multipart output: %+v", parts)
	}

	hashG := New(map[string]interface{}{
		"patterns":    []interface{}{`CUST-[0-9]{6}`},
		"remediation": "hash",
	})
	hashIn := makeInput("Account CUST-482910")
	hashG.Check(context.Background(), hashIn)
	var hashed string
	if err := json.Unmarshal(hashIn.Request.Messages[0].Content, &hashed); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(hashed, "[SHA:") || strings.Contains(hashed, "CUST-482910") {
		t.Fatalf("hash remediation output = %q", hashed)
	}
}

func TestBlocklistGuardrail_CustomRegexValidateConfig(t *testing.T) {
	for _, cfg := range []map[string]interface{}{
		{"patterns": []interface{}{`CUST-[0-9]{6}`}},
		{"words": []interface{}{}, "patterns": []interface{}{`CUST-[0-9]{6}`}},
		{"words": []interface{}{"bad"}, "patterns": []interface{}{}},
		{"words": []interface{}{"bad"}, "patterns": []interface{}{`CUST-[0-9]{6}`}},
	} {
		if err := New(cfg).ValidateConfig(); err != nil {
			t.Errorf("valid config %+v rejected: %v", cfg, err)
		}
	}

	for _, cfg := range []map[string]interface{}{
		{"patterns": "not-a-slice"},
		{"patterns": []interface{}{}},
		{"words": []interface{}{}, "patterns": []interface{}{}},
		{"patterns": []interface{}{"   "}},
		{"patterns": []interface{}{`[unclosed-sentinel`}},
	} {
		err := New(cfg).ValidateConfig()
		if err == nil {
			t.Errorf("invalid config %+v accepted", cfg)
			continue
		}
		if strings.Contains(err.Error(), "unclosed-sentinel") {
			t.Errorf("validation error leaked raw pattern: %v", err)
		}
	}
}

func TestBlocklistGuardrail_ZeroLengthRegexDoesNotCorruptText(t *testing.T) {
	g := New(map[string]interface{}{"patterns": []interface{}{`^`}})
	input := makeInput("ordinary prompt")
	input.Action = guardrails.ActionRedact
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected match")
	}
	var got string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &got); err != nil {
		t.Fatal(err)
	}
	if got != "ordinary prompt" {
		t.Fatalf("zero-length regex mutated content to %q", got)
	}
}
