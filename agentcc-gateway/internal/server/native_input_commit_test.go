package server

import (
	"bytes"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestResponsesCaseVariantFieldRedactsWireBody(t *testing.T) {
	apiKey := "sk-1234567890abcdefghijklmno"
	awsKey := "AKIAIOSFODNN7EXAMPLE"
	gr := &tenant.GuardrailConfig{
		PipelineMode: "parallel",
		Checks: map[string]*tenant.GuardrailCheck{
			"pii-detection": {
				Enabled:             true,
				Action:              "log",
				ConfidenceThreshold: 0.5,
				Config: map[string]interface{}{
					"remediation": "redact",
					"entities":    []interface{}{"api_key", "aws_key"},
				},
			},
		},
	}
	reply := `{"model":"gpt-5.5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}]}`
	f := newRuntimeR5Fixture(t, gr, reply, nil)

	reqBody := `{"model":"gpt-5.5","INSTRUCTIONS":"Use ` + awsKey + `","Input":"Token ` + apiKey + `","reasoning":{"effort":"low"}}`
	status, body, calls := f.send(t, "POST", "/v1/responses", reqBody, map[string]string{
		"Authorization": "Bearer sk-agentcc-r5-a",
	})
	if status != 200 || len(calls) != 1 {
		t.Fatalf("status=%d calls=%d body=%s", status, len(calls), body)
	}
	if bytes.Contains(calls[0], []byte(apiKey)) || bytes.Contains(calls[0], []byte(awsKey)) {
		t.Fatalf("credential survived in forwarded responses body: %s", calls[0])
	}
	var forwarded map[string]json.RawMessage
	if err := json.Unmarshal(calls[0], &forwarded); err != nil {
		t.Fatalf("forwarded body invalid JSON: %v", err)
	}
	if _, exists := forwarded["Input"]; exists {
		t.Fatalf("case-variant Input key survived in forwarded body: %s", calls[0])
	}
	if _, exists := forwarded["INSTRUCTIONS"]; exists {
		t.Fatalf("case-variant INSTRUCTIONS key survived in forwarded body: %s", calls[0])
	}
	if !bytes.Contains(forwarded["input"], []byte("[REDACTED:api_key]")) {
		t.Fatalf("canonical input not redacted: %s", forwarded["input"])
	}
	if !bytes.Contains(forwarded["instructions"], []byte("[REDACTED:aws_key]")) {
		t.Fatalf("canonical instructions not redacted: %s", forwarded["instructions"])
	}
	if !bytes.Contains(forwarded["reasoning"], []byte(`"low"`)) {
		t.Fatalf("unknown reasoning field not preserved: %s", calls[0])
	}
}

func TestResponsesDuplicateAndCaseVariantKeysRejectedBeforeInspection(t *testing.T) {
	cases := []struct {
		name string
		body string
	}{
		{
			name: "exact_duplicate_input",
			body: `{"model":"gpt-5.5","input":"safe","input":"sk-1234567890abcdefghijklmno"}`,
		},
		{
			name: "case_variant_duplicate_input",
			body: `{"model":"gpt-5.5","input":"safe","Input":"sk-1234567890abcdefghijklmno"}`,
		},
		{
			name: "case_variant_duplicate_instructions",
			body: `{"model":"gpt-5.5","instructions":"a","INSTRUCTIONS":"b","input":"hello"}`,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			capture := &runtimeR5Capture{stage: guardrails.StagePre}
			gr := &tenant.GuardrailConfig{PipelineMode: "parallel"}
			reply := `{"model":"gpt-5.5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}]}`
			f := newRuntimeR5Fixture(t, gr, reply, capture)

			status, body, calls := f.send(t, "POST", "/v1/responses", tc.body, map[string]string{
				"Authorization": "Bearer sk-agentcc-r5-a",
			})
			if status != 400 {
				t.Fatalf("status=%d want=400 body=%s", status, body)
			}
			if len(calls) != 0 {
				t.Fatalf("expected 0 provider calls, got %d", len(calls))
			}
			capture.mu.Lock()
			inspected := len(capture.views)
			capture.mu.Unlock()
			if inspected != 0 {
				t.Fatalf("expected 0 guardrail inspections before 400 refusal, got %d", inspected)
			}
			if bytes.Contains(body, []byte("sk-1234567890abcdefghijklmno")) {
				t.Fatalf("400 response echoed credential: %s", body)
			}
		})
	}
}

func TestResponsesFinalBodyScanRejectsWithoutEcho(t *testing.T) {
	apiKey := "sk-1234567890abcdefghijklmno"
	gr := &tenant.GuardrailConfig{
		PipelineMode: "parallel",
		Checks: map[string]*tenant.GuardrailCheck{
			"pii-detection": {
				Enabled:             true,
				Action:              "log",
				ConfidenceThreshold: 0.5,
				Config: map[string]interface{}{
					"remediation": "redact",
					"entities":    []interface{}{"api_key"},
				},
			},
		},
	}
	reply := `{"model":"gpt-5.5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}]}`
	f := newRuntimeR5Fixture(t, gr, reply, nil)

	// Same credential appears in input (redacted) and in uninspected metadata:
	// final-body scan must catch the surviving credential and reject without echoing it.
	reqBody := `{"model":"gpt-5.5","input":"Use ` + apiKey + `","metadata":{"trace_note":"` + apiKey + `"}}`
	status, body, calls := f.send(t, "POST", "/v1/responses", reqBody, map[string]string{
		"Authorization": "Bearer sk-agentcc-r5-a",
	})
	if status != 403 {
		t.Fatalf("status=%d want=403 body=%s", status, body)
	}
	if len(calls) != 0 {
		t.Fatalf("expected 0 provider calls on final-body scan hit, got %d", len(calls))
	}
	if !bytes.Contains(body, []byte("input_redaction_failed")) {
		t.Fatalf("expected input_redaction_failed code in response: %s", body)
	}
	if bytes.Contains(body, []byte(apiKey)) {
		t.Fatalf("rejection response echoed credential: %s", body)
	}

	// Verify scan catches JSON unicode-escaped credentials as well as literal bytes.
	escaped := []byte(`{"input":"safe","extra":"\u0073k-1234567890abcdefghijklmno"}`)
	if !scanWireBodyForRedactedValues(escaped, []string{apiKey}) {
		t.Fatal("scanWireBodyForRedactedValues missed unicode-escaped credential")
	}
	clean := []byte(`{"input":"Use [REDACTED:api_key]"}`)
	if scanWireBodyForRedactedValues(clean, []string{apiKey}) {
		t.Fatal("scanWireBodyForRedactedValues reported false positive on clean body")
	}
}

func TestNativeAnthropicAndGenAIInputRemediation(t *testing.T) {
	apiKey := "sk-1234567890abcdefghijklmno"
	gr := &tenant.GuardrailConfig{
		PipelineMode: "parallel",
		Checks: map[string]*tenant.GuardrailCheck{
			"pii-detection": {
				Enabled:             true,
				Action:              "log",
				ConfidenceThreshold: 0.5,
				Config: map[string]interface{}{
					"remediation": "redact",
					"entities":    []interface{}{"api_key"},
				},
			},
		},
	}

	t.Run("anthropic_redacts_and_preserves_extra", func(t *testing.T) {
		reply := `{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"text","text":"ok"}]}`
		f := newRuntimeR5Fixture(t, gr, reply, nil)
		reqBody := `{"model":"claude-sonnet-5-5","max_tokens":16,"system":"Sys ` + apiKey + `","messages":[{"role":"user","content":"Key ` + apiKey + `"}],"thinking":{"type":"enabled","budget_tokens":1024}}`
		status, body, calls := f.send(t, "POST", "/v1/messages", reqBody, map[string]string{
			"Authorization": "Bearer sk-agentcc-r5-a",
		})
		if status != 200 || len(calls) != 1 {
			t.Fatalf("status=%d calls=%d body=%s", status, len(calls), body)
		}
		if bytes.Contains(calls[0], []byte(apiKey)) {
			t.Fatalf("credential survived in forwarded anthropic body: %s", calls[0])
		}
		if !bytes.Contains(calls[0], []byte("[REDACTED:api_key]")) {
			t.Fatalf("redaction marker missing from forwarded anthropic body: %s", calls[0])
		}
		if !bytes.Contains(calls[0], []byte(`"budget_tokens":1024`)) {
			t.Fatalf("thinking field not preserved in forwarded anthropic body: %s", calls[0])
		}
	})

	t.Run("anthropic_scan_hit_rejects_without_echo", func(t *testing.T) {
		reply := `{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"text","text":"ok"}]}`
		f := newRuntimeR5Fixture(t, gr, reply, nil)
		reqBody := `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"Key ` + apiKey + `"}],"metadata":{"user_id":"` + apiKey + `"}}`
		status, body, calls := f.send(t, "POST", "/v1/messages", reqBody, map[string]string{
			"Authorization": "Bearer sk-agentcc-r5-a",
		})
		if status != 403 || len(calls) != 0 {
			t.Fatalf("status=%d calls=%d body=%s", status, len(calls), body)
		}
		if bytes.Contains(body, []byte(apiKey)) {
			t.Fatalf("anthropic rejection echoed credential: %s", body)
		}
	})

	t.Run("genai_redacts_and_preserves_config", func(t *testing.T) {
		reply := `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]}}]}`
		f := newRuntimeR5Fixture(t, gr, reply, nil)
		reqBody := `{"systemInstruction":{"parts":[{"text":"Sys ` + apiKey + `"}]},"contents":[{"role":"user","parts":[{"text":"Key ` + apiKey + `"}]}],"generationConfig":{"temperature":0.2}}`
		status, body, calls := f.send(t, "POST", "/v1beta/models/gemini-3.8-flash:generateContent", reqBody, map[string]string{
			"Authorization": "Bearer sk-agentcc-r5-a",
		})
		if status != 200 || len(calls) != 1 {
			t.Fatalf("status=%d calls=%d body=%s", status, len(calls), body)
		}
		if bytes.Contains(calls[0], []byte(apiKey)) {
			t.Fatalf("credential survived in forwarded genai body: %s", calls[0])
		}
		if !bytes.Contains(calls[0], []byte("[REDACTED:api_key]")) {
			t.Fatalf("redaction marker missing from forwarded genai body: %s", calls[0])
		}
		if !bytes.Contains(calls[0], []byte(`"temperature":0.2`)) {
			t.Fatalf("generationConfig not preserved in forwarded genai body: %s", calls[0])
		}
	})

	t.Run("genai_scan_hit_rejects_without_echo", func(t *testing.T) {
		reply := `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]}}]}`
		f := newRuntimeR5Fixture(t, gr, reply, nil)
		reqBody := `{"contents":[{"role":"user","parts":[{"text":"Key ` + apiKey + `"}]}],"cachedContent":"` + apiKey + `"}`
		status, body, calls := f.send(t, "POST", "/v1beta/models/gemini-3.8-flash:generateContent", reqBody, map[string]string{
			"Authorization": "Bearer sk-agentcc-r5-a",
		})
		if status != 403 || len(calls) != 0 {
			t.Fatalf("status=%d calls=%d body=%s", status, len(calls), body)
		}
		if bytes.Contains(body, []byte(apiKey)) {
			t.Fatalf("genai rejection echoed credential: %s", body)
		}
	})
}
