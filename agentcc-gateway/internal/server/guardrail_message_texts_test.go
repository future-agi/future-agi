package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/validation"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// messageItem is an output item of the Responses API with this text.
func messageItem(text string) string {
	quoted, _ := json.Marshal(text)
	return fmt.Sprintf(`{"type":"message","status":"completed","role":"assistant","content":[{"type":"output_text","text":%s,"annotations":[]}]}`, quoted)
}

// serveMessages answers /v1/responses with a message for each text, whole or streamed.
func serveMessages(texts []string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		r.Body = io.NopCloser(bytes.NewReader(body))
		if r.URL.Path != "/v1/responses" {
			return
		}
		var req struct {
			Stream bool `json:"stream"`
		}
		_ = json.Unmarshal(body, &req)
		var items, events []string
		for place, text := range texts {
			items = append(items, messageItem(text))
			quoted, _ := json.Marshal(text)
			events = append(events, fmt.Sprintf("event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"item_id\":\"item_%d\",\"output_index\":%d,\"content_index\":0,\"delta\":%s}", place, place, quoted))
		}
		response := fmt.Sprintf(`{"id":"resp_1","object":"response","created_at":1760000000,"status":"completed","model":"gpt-4o","output":[%s],"usage":{"input_tokens":5,"output_tokens":9,"total_tokens":14}}`, strings.Join(items, ","))
		if req.Stream {
			writeSSE(w, append(events, `event: response.completed`+"\n"+`data: {"type":"response.completed","response":`+response+`}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, response)
	}
}

// loggedAnswer is the text of the one choice in the answer that the log has.
func loggedAnswer(t *testing.T, entry map[string]any) string {
	t.Helper()
	raw, _ := json.Marshal(entry["response_body"])
	var logged models.ChatCompletionResponse
	if err := json.Unmarshal(raw, &logged); err != nil || len(logged.Choices) != 1 {
		t.Fatalf("logged answer %s (%v), want one choice", raw, err)
	}
	if strings.Contains(string(raw), "MessageTexts") {
		t.Errorf("the log has the texts of the messages: %s", raw)
	}
	text, _ := guardrails.ContentText(logged.Choices[0].Message.Content)
	return text
}

// A check on the answer reads each message of a Responses API answer and their joined
// text, whole or streamed. An answer that passes goes out as it came, with one choice and
// its own usage in the log.
func TestAnswerCheck_ReadsEachMessageOfAResponsesAnswer(t *testing.T) {
	words := func(wholeWord bool) guardrails.Guardrail {
		return blocklist.New(map[string]interface{}{"words": []interface{}{"falcon"}, "whole_word": wholeWord})
	}
	for _, tc := range []struct {
		name    string
		check   guardrails.Guardrail
		texts   []string
		blocked bool
	}{
		{"a word in the second message", words(true), []string{"my", "falcon flies"}, true},
		{"a word across messages", words(false), []string{"a fal", "con flies"}, true},
		{"a number in the last message", pii.New(map[string]interface{}{"entities": []interface{}{"ssn"}}), []string{"Hello.", "Order", "123-45-6789 flies"}, true},
		{"nothing", words(true), []string{"my", "owl flies"}, false},
		{"a length that the whole answer has", validation.New(map[string]interface{}{"min_message_length": 9}), []string{"my ", "owl flies"}, false},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream %t", tc.name, stream), func(t *testing.T) {
				setup := postBlockSetup{upstream: serveMessages(tc.texts), capture: true}
				_, plain := newPostBlockGateway(t, setup).do(t, "/v1/responses", responsesBody(stream))
				setup.staticRule = tc.check.Name()
				setup.checks = map[string]guardrails.Guardrail{tc.check.Name(): tc.check}
				g := newPostBlockGateway(t, setup)
				code, body := g.do(t, "/v1/responses", responsesBody(stream))
				entry := g.entry(t)
				if entry["prompt_tokens"] != float64(5) || entry["completion_tokens"] != float64(9) {
					t.Errorf("logged tokens %v and %v, want 5 and 9", entry["prompt_tokens"], entry["completion_tokens"])
				}
				if !tc.blocked {
					if got, want := heldIDs.ReplaceAllString(body, "ID"), heldIDs.ReplaceAllString(plain, "ID"); code != http.StatusOK || got != want {
						t.Errorf("status %d, body %s, want %s", code, got, want)
					}
					if got, want := loggedAnswer(t, entry), strings.Join(tc.texts, ""); got != want {
						t.Errorf("logged answer %q, want %q", got, want)
					}
					return
				}
				want := http.StatusForbidden
				if stream {
					want = http.StatusOK // the stream ends with the error
				}
				if code != want || !strings.Contains(body, "content_blocked") || strings.Contains(body, "flies") {
					t.Errorf("status %d, body %s, want %d and a refusal alone", code, body, want)
				}
				if entry["status_code"] != float64(http.StatusForbidden) {
					t.Errorf("logged status %v, want 403", entry["status_code"])
				}
			})
		}
	}
}

// serveChainedChatStream answers /v1/chat/completions with a chained-redaction answer.
func serveChainedChatStream(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/v1/chat/completions" {
		return
	}
	var req models.ChatCompletionRequest
	_ = json.NewDecoder(r.Body).Decode(&req)
	if !req.Stream {
		http.Error(w, "this upstream answers streams only", http.StatusBadRequest)
		return
	}
	writeSSE(w, []string{
		`data: {"id":"chain","object":"chat.completion.chunk","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"delta":{"role":"assistant","content":"Order "}}]}`,
		`data: {"id":"chain","object":"chat.completion.chunk","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"delta":{"content":"123-45-6789 falcon"}}]}`,
		`data: {"id":"chain","object":"chat.completion.chunk","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`,
		"data: [DONE]",
	})
}

// Chained response redactions retain the separate Responses API messages for later checks.
func TestAnswerRedaction_ChainedRulesKeepMessageTexts(t *testing.T) {
	words := map[string]interface{}{"words": []interface{}{"falcon"}, "whole_word": true}
	entities := map[string]interface{}{"entities": []interface{}{"ssn"}}
	setup := postBlockSetup{
		upstream:  serveMessages([]string{"Order", "123-45-6789 falcon"}),
		capture:   true,
		streaming: &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
		rules: []config.GuardrailRuleConfig{
			{Name: "keyword-blocklist", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5},
			{Name: "pii-detection", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5},
		},
		checks: map[string]guardrails.Guardrail{
			"keyword-blocklist": blocklist.New(words),
			"pii-detection":     pii.New(entities),
		},
	}
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %t", stream), func(t *testing.T) {
			g := newPostBlockGateway(t, setup)
			code, body := g.do(t, "/v1/responses", responsesBody(stream))
			got := loggedAnswer(t, g.entry(t))
			if code != http.StatusOK || got != "Order[REDACTED:ssn] [REDACTED:blocklist]" ||
				strings.Contains(got, "123-45-6789") || strings.Contains(got, "falcon") {
				t.Fatalf("chained redaction failed: status=%d answer=%q body=%s", code, got, body)
			}
		})
	}

	chat := newPostBlockGateway(t, postBlockSetup{
		upstream:  serveChainedChatStream,
		streaming: &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"},
		rules:     setup.rules,
		checks:    setup.checks,
	})
	code, body := chat.do(t, "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hello"}]}`)
	if code != http.StatusOK {
		t.Fatalf("chat stream status=%d body=%s", code, body)
	}
	text, finished := streamedText(parseWireStream(t, body))
	if !finished || text != "Order [REDACTED:ssn] [REDACTED:blocklist]" ||
		strings.Contains(text, "123-45-6789") || strings.Contains(text, "falcon") {
		t.Fatalf("chat stream chained redaction failed: finished=%t text=%q body=%s", finished, text, body)
	}
}

// A mask of a number that only the message by itself shows is in the log's one choice.
func TestAnswerCheck_MasksInOneMessageOfAResponsesAnswer(t *testing.T) {
	check := pii.New(map[string]interface{}{"remediation": "mask", "entities": []interface{}{"ssn"}})
	for _, stream := range []bool{false, true} {
		g := newPostBlockGateway(t, postBlockSetup{upstream: serveMessages([]string{"Order", "123-45-6789 flies"}), capture: true,
			staticRule: check.Name(), action: "log", checks: map[string]guardrails.Guardrail{check.Name(): check}})
		if code, body := g.do(t, "/v1/responses", responsesBody(stream)); code != http.StatusOK || !strings.Contains(body, "flies") {
			t.Fatalf("stream %t: status %d, body %s", stream, code, body)
		}
		if got := loggedAnswer(t, g.entry(t)); got != "Order*** flies" {
			t.Errorf("stream %t: logged answer %q, want the number masked", stream, got)
		}
	}
}

// The view of a whole Responses API answer that a key's policies read has the text of
// each message as well.
func TestResponsesProjectionKeepsTheTextOfEachMessage(t *testing.T) {
	for _, tc := range []struct {
		texts, messages []string
	}{
		{[]string{"a fal", "con"}, []string{"a fal", "con"}},
		{[]string{"falcon"}, nil},
	} {
		var items []string
		for _, text := range tc.texts {
			items = append(items, messageItem(text))
		}
		projection, complete := nativeOutputProjection("responses", []byte(`{"id":"resp_1","status":"completed","output":[`+strings.Join(items, ",")+`]}`))
		if !complete || len(projection.Choices) != 1 || !slices.Equal(projection.Choices[0].MessageTexts, tc.messages) {
			t.Errorf("%q: projection %+v, complete %t, want one choice with the messages %q", tc.texts, projection, complete, tc.messages)
		}
	}
}

// A stream of several messages is one choice with the text of each beside it, by what the
// stream says of them: their places, their ids or the whole answer in its last event.
func TestResponsesStreamKeepsTheTextOfEachMessage(t *testing.T) {
	delta := func(keys, text string) string {
		return fmt.Sprintf(`{"type":"response.output_text.delta",%s"delta":%q}`, keys, text)
	}
	const first, second = `"output_index":0,`, `"output_index":1,`
	whole := responsesEnd("completed", messageItem("one"), messageItem("two"))
	for _, tc := range []struct {
		name     string
		stream   string
		text     string
		messages []string
	}{
		{"by place, cut off", sse(delta(first, "o"), delta(first, "ne"), delta(second, "two")), "onetwo", []string{"one", "two"}},
		{"by id", sse(delta(`"item_id":"a",`, "one"), delta(`"item_id":"b",`, "two"), responsesEnd("completed")), "onetwo", []string{"one", "two"}},
		{"in turns", sse(delta(second, "t"), delta(first, "one"), delta(second, "wo"), whole), "tonewo", []string{"one", "two"}},
		{"by the last event", sse(delta("", "one"), delta("", "two"), whole), "onetwo", []string{"one", "two"}},
		{"the last event alone", sse(whole), "onetwo", []string{"one", "two"}},
		{"another id in each event", sse(delta(`"item_id":"a",`+first, "one"), delta(`"item_id":"b",`+first, "two"), responsesEnd("completed")), "onetwo", nil},
		{"with neither", sse(delta("", "one"), delta("", "two"), responsesEnd("completed")), "onetwo", nil},
		{"one message", sse(delta(first, "one"), responsesEnd("completed", messageItem("one"))), "one", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := newSSEAnswer(true, newResponsesEvents)
			readStream(a, tc.stream)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			a.giveTo(t.Context(), rc)
			if !a.complete() || rc.Response == nil || len(rc.Response.Choices) != 1 {
				t.Fatalf("read whole %t, answer %+v, want one choice", a.complete(), rc.Response)
			}
			choice := rc.Response.Choices[0]
			if text, _ := guardrails.ContentText(choice.Message.Content); text != tc.text || !slices.Equal(choice.MessageTexts, tc.messages) {
				t.Errorf("text %q and messages %q, want %q and %q", text, choice.MessageTexts, tc.text, tc.messages)
			}
		})
	}
}
