package server

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type streamResponseRedactor struct{}

func (streamResponseRedactor) Name() string            { return "stream-response-redactor" }
func (streamResponseRedactor) Stage() guardrails.Stage { return guardrails.StagePost }
func (streamResponseRedactor) MutatesInput() bool      { return true }
func (streamResponseRedactor) Check(_ context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil || input.Response == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	changed := false
	for i := range input.Response.Choices {
		message := &input.Response.Choices[i].Message
		if content, ok := models.ContentText(message.Content); ok && strings.Contains(content, "DROP "+"TABLE") {
			message.Content, _ = json.Marshal(strings.ReplaceAll(content, "DROP "+"TABLE", "[REDACTED]"))
			changed = true
		}
		if message.Refusal != nil && strings.Contains(*message.Refusal, "DROP "+"TABLE") {
			refusal := strings.ReplaceAll(*message.Refusal, "DROP "+"TABLE", "[REDACTED]")
			message.Refusal = &refusal
			changed = true
		}
		if message.Audio != nil && strings.Contains(message.Audio.Transcript, "DROP "+"TABLE") {
			message.Audio.Transcript = strings.ReplaceAll(message.Audio.Transcript, "DROP "+"TABLE", "[REDACTED]")
			message.Audio.Data = ""
			changed = true
		}
	}
	if !changed {
		return &guardrails.CheckResult{Pass: true}
	}
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "response redacted"}
}

func serveCleanStream(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/v1/chat/completions" {
		return
	}
	var req models.ChatCompletionRequest
	_ = json.NewDecoder(r.Body).Decode(&req)
	if !req.Stream {
		http.Error(w, "this upstream answers streams only", http.StatusBadRequest)
		return
	}
	model, _ := json.Marshal(req.Model)
	writeSSE(w, []string{
		`data: {"id":"clean","object":"chat.completion.chunk","created":1760000000,"model":` + string(model) + `,"choices":[{"index":0,"delta":{"role":"assistant","content":"clean answer"}}]}`,
		`data: {"id":"clean","object":"chat.completion.chunk","created":1760000000,"model":` + string(model) + `,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}`,
		"data: [DONE]",
	})
}

type streamPromptOnlyMatch struct {
	checks atomic.Int32
}

func (m *streamPromptOnlyMatch) Name() string            { return "stream-prompt-only-match" }
func (m *streamPromptOnlyMatch) Stage() guardrails.Stage { return guardrails.StagePost }
func (*streamPromptOnlyMatch) MutatesInput() bool        { return false }
func (m *streamPromptOnlyMatch) Check(_ context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil || input.Request == nil || len(input.Request.Messages) == 0 {
		return &guardrails.CheckResult{Pass: true}
	}
	prompt, ok := models.ContentText(input.Request.Messages[0].Content)
	if !ok || !strings.Contains(prompt, "prompt match") {
		return &guardrails.CheckResult{Pass: true}
	}
	m.checks.Add(1)
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "prompt match"}
}

func TestHandleStream_RedactModeRewritesAnswerLogAndUsage(t *testing.T) {
	g := newPostBlockGateway(t, postBlockSetup{
		staticRule: "stream-response-redactor",
		action:     "redact",
		capture:    true,
		streaming:  &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
		upstream:   serveLeakThenUsageChunk,
		checks:     map[string]guardrails.Guardrail{"stream-response-redactor": streamResponseRedactor{}},
	})
	code, body := g.do(t, "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hello"}]}`)
	if code != http.StatusOK {
		t.Fatalf("status %d, body %s", code, body)
	}
	chunks := parseWireStream(t, body)
	var text strings.Builder
	finish := 0
	for _, chunk := range chunks {
		for _, choice := range chunk.Choices {
			if choice.Delta.Content != nil {
				text.WriteString(*choice.Delta.Content)
			}
			if choice.FinishReason != nil {
				finish++
			}
		}
	}
	if strings.Contains(text.String(), "DROP "+"TABLE") || !strings.Contains(text.String(), "[REDACTED]") {
		t.Fatalf("stream text was not redacted: %q", text.String())
	}
	if finish != 1 {
		t.Fatalf("got %d finish chunks, want one", finish)
	}
	last, _ := usageOnTheFinishChunk(t, chunks, body)
	if !usageIs(last.Usage, 5, 9, 14) {
		t.Fatalf("finish usage = %+v, want 5/9/14", last.Usage)
	}
	entry := g.entry(t)
	encoded, _ := json.Marshal(entry)
	if strings.Contains(string(encoded), "DROP "+"TABLE") || strings.Count(string(encoded), "[REDACTED]") != 1 ||
		!strings.Contains(string(encoded), `"outcome":"redacted"`) || strings.Contains(string(encoded), "forwarded unchanged") {
		t.Fatalf("log body was not a single redacted answer: %s", encoded)
	}
}

func TestHandleStream_RedactModePromptOnlyMatchKeepsAnswer(t *testing.T) {
	promptCheck := &streamPromptOnlyMatch{}
	g := newPostBlockGateway(t, postBlockSetup{
		staticRule: "stream-prompt-only-match",
		action:     "block",
		orgCheck:   true,
		streaming:  &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
		checks:     map[string]guardrails.Guardrail{"stream-prompt-only-match": promptCheck},
		upstream:   serveCleanStream,
	})
	code, body := g.do(t, "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"prompt match"}]}`)
	if code != http.StatusOK || strings.Contains(body, `"error"`) || !strings.Contains(body, "clean answer") {
		t.Fatalf("prompt-only match dropped the clean stream: status=%d body=%s", code, body)
	}
	if got := promptCheck.checks.Load(); got == 0 {
		t.Fatal("prompt-only check never received the non-nil request")
	}
	chunks := parseWireStream(t, body)
	text, finished := streamedText(chunks)
	if text != "clean answer" || !finished {
		t.Fatalf("streamed clean answer = %q, finished=%t; body=%s", text, finished, body)
	}
}

func TestHandleStream_RedactModeChecksRefusalAndAudioTranscript(t *testing.T) {
	for _, name := range []string{"refusal-leak", "audio-leak"} {
		t.Run(name, func(t *testing.T) {
			message := refusalAudioCases()[name]
			g := newPostBlockGateway(t, postBlockSetup{
				staticRule: "stream-response-redactor",
				action:     "redact",
				streaming:  &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
				checks:     map[string]guardrails.Guardrail{"stream-response-redactor": streamResponseRedactor{}},
				upstream:   refusalAudioUpstream(message),
			})
			code, body := g.do(t, "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hello"}]}`)
			if code != http.StatusOK || strings.Contains(body, "DROP "+"TABLE") ||
				(strings.HasPrefix(name, "audio") && strings.Contains(body, "SGVsbG8=")) {
				t.Fatalf("raw %s escaped: status=%d body=%s", name, code, body)
			}
			want := strings.ReplaceAll(message.text, "DROP "+"TABLE", "[REDACTED]")
			var content strings.Builder
			var refusal strings.Builder
			var transcript strings.Builder
			audioCount := 0
			for _, event := range sseEvents(body) {
				if event == "[DONE]" {
					continue
				}
				var chunk models.StreamChunk
				if err := json.Unmarshal([]byte(event), &chunk); err != nil {
					t.Fatalf("stream event is not a chat chunk: %v; event=%s", err, event)
				}
				for _, choice := range chunk.Choices {
					if choice.Delta.Content != nil {
						content.WriteString(*choice.Delta.Content)
					}
					if choice.Delta.Refusal != nil {
						refusal.WriteString(*choice.Delta.Refusal)
					}
					if choice.Delta.Audio != nil {
						audioCount++
						transcript.WriteString(choice.Delta.Audio.Transcript)
						if choice.Delta.Audio.Data != "" {
							t.Fatalf("redacted audio still carries raw data %q; body=%s", choice.Delta.Audio.Data, body)
						}
					}
				}
			}
			switch {
			case content.Len() != 0:
				t.Fatalf("refusal/audio payload was duplicated as content %q; body=%s", content.String(), body)
			case strings.HasPrefix(name, "refusal") && refusal.String() != want:
				t.Fatalf("stream refusal = %q, want %q; body=%s", refusal.String(), want, body)
			case strings.HasPrefix(name, "audio") && (audioCount == 0 || transcript.String() != want):
				t.Fatalf("stream audio transcript = %q in %d chunks, want %q; body=%s", transcript.String(), audioCount, want, body)
			}
		})
	}
}

func TestHandleStream_RedactModePreservesToolCallWithEmptyArguments(t *testing.T) {
	form := answerCallForms[0]
	form.message = strings.ReplaceAll(form.message, `"arguments":"{}"`, `"arguments":""`)
	form.delta = strings.ReplaceAll(form.delta, `"arguments":"{}"`, `"arguments":""`)
	g := newPostBlockGateway(t, postBlockSetup{
		staticRule: "stream-response-redactor",
		action:     "redact",
		streaming:  &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
		checks:     map[string]guardrails.Guardrail{"stream-response-redactor": streamResponseRedactor{}},
		upstream:   callingUpstream(form.message, form.delta, "tool_calls"),
	})
	code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
	if code != http.StatusOK || strings.Contains(body, `"error"`) || !strings.Contains(body, `"arguments":""`) {
		t.Fatalf("empty-argument tool call was dropped: status=%d body=%s", code, body)
	}
	if strings.Count(body, `"name":"delete_all"`) != 1 {
		t.Fatalf("empty-argument tool call was emitted more than once: body=%s", body)
	}
}

type streamToolRedactor struct{}

func (streamToolRedactor) Name() string            { return "stream-tool-redactor" }
func (streamToolRedactor) Stage() guardrails.Stage { return guardrails.StagePost }
func (streamToolRedactor) MutatesInput() bool      { return true }
func (streamToolRedactor) Check(_ context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil || input.Response == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	changed := false
	for i := range input.Response.Choices {
		for j := range input.Response.Choices[i].Message.ToolCalls {
			args := input.Response.Choices[i].Message.ToolCalls[j].Function.Arguments
			if strings.Contains(args, "secret") {
				input.Response.Choices[i].Message.ToolCalls[j].Function.Arguments = strings.ReplaceAll(args, "secret", "[REDACTED]")
				changed = true
			}
		}
	}
	if !changed {
		return &guardrails.CheckResult{Pass: true}
	}
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "tool arguments redacted"}
}

func TestHandleStream_RedactModeEmitsToolCallOnce(t *testing.T) {
	form := answerCallForms[0]
	form.message = strings.ReplaceAll(form.message, `"{}"`, `"{\"value\":\"secret\"}"`)
	form.delta = strings.ReplaceAll(form.delta, `"{}"`, `"{\"value\":\"secret\"}"`)
	g := newPostBlockGateway(t, postBlockSetup{
		staticRule: "stream-tool-redactor",
		action:     "redact",
		streaming:  &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
		checks:     map[string]guardrails.Guardrail{"stream-tool-redactor": streamToolRedactor{}},
		upstream:   callingUpstream(form.message, form.delta, "tool_calls"),
	})
	code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
	if code != http.StatusOK || strings.Contains(body, "secret") || strings.Count(body, "delete_all") != 1 {
		t.Fatalf("tool call was not redacted once: status=%d body=%s", code, body)
	}
}
