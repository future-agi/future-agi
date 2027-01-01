package gemini

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateMessage_MissingThoughtSignatureUsesDummyFallback(t *testing.T) {
	cases := []struct {
		name         string
		content      json.RawMessage
		toolCalls    []models.ToolCall
		wantText     string
		wantCallSigs []string
	}{
		{
			name: "single unsigned tool call",
			toolCalls: []models.ToolCall{
				{
					ID:   "call_plain",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{"city":"Paris"}`,
					},
				},
			},
			wantCallSigs: []string{dummyThoughtSignature},
		},
		{
			name: "empty signature suffix falls back to sentinel",
			toolCalls: []models.ToolCall{
				{
					ID:   "call_empty::sig::",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{dummyThoughtSignature},
		},
		{
			name: "whitespace signature suffix falls back to sentinel",
			toolCalls: []models.ToolCall{
				{
					ID:   "call_ws::sig::   ",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{dummyThoughtSignature},
		},
		{
			name:    "text plus unsigned tool call places sentinel on functionCall part",
			content: mustJSON("Checking weather."),
			toolCalls: []models.ToolCall{
				{
					ID:   "call_with_text",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{"city":"Tokyo"}`,
					},
				},
			},
			wantText:     "Checking weather.",
			wantCallSigs: []string{dummyThoughtSignature},
		},
		{
			name: "parallel unsigned tool calls place sentinel on first call only",
			toolCalls: []models.ToolCall{
				{
					ID:   "call_a",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
				{
					ID:   "call_b",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_time",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{dummyThoughtSignature, ""},
		},
		{
			name: "parallel calls with unsigned first and signed second keep second signature",
			toolCalls: []models.ToolCall{
				{
					ID:   "call_a",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
				{
					ID:   "call_b::sig::sig-second",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_time",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{dummyThoughtSignature, "sig-second"},
		},
		{
			name: "parallel calls with signed first preserve real signature without dummy",
			toolCalls: []models.ToolCall{
				{
					ID:   "call_a::sig::sig-real",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
				{
					ID:   "call_b",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_time",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{"sig-real", ""},
		},
		{
			name: "extra_content google thought_signature recovered before dummy fallback",
			toolCalls: []models.ToolCall{
				{
					ID:           "call_plain",
					Type:         "function",
					ExtraContent: json.RawMessage(`{"google":{"thought_signature":"sig-from-extra"}}`),
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{"city":"Paris"}`,
					},
				},
			},
			wantCallSigs: []string{"sig-from-extra"},
		},
		{
			name: "empty extra_content google thought_signature falls back to dummy sentinel",
			toolCalls: []models.ToolCall{
				{
					ID:           "call_plain",
					Type:         "function",
					ExtraContent: json.RawMessage(`{"google":{"thought_signature":"   "}}`),
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{dummyThoughtSignature},
		},
		{
			name: "id signature takes precedence over extra_content signature",
			toolCalls: []models.ToolCall{
				{
					ID:           "call_a::sig::sig-id",
					Type:         "function",
					ExtraContent: json.RawMessage(`{"google":{"thought_signature":"sig-extra"}}`),
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{}`,
					},
				},
			},
			wantCallSigs: []string{"sig-id"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			msg := models.Message{
				Role:      "assistant",
				Content:   tc.content,
				ToolCalls: tc.toolCalls,
			}
			gc, _ := translateMessage(msg, nil)

			partIdx := 0
			if tc.wantText != "" {
				if len(gc.Parts) == 0 || gc.Parts[0].Text != tc.wantText {
					t.Fatalf("Parts[0] = %+v, want text %q", gc.Parts, tc.wantText)
				}
				if gc.Parts[0].ThoughtSignature != "" {
					t.Errorf("text part ThoughtSignature = %q, want empty", gc.Parts[0].ThoughtSignature)
				}
				partIdx = 1
			}

			var gotSigs []string
			for _, p := range gc.Parts[partIdx:] {
				if p.FunctionCall == nil {
					t.Fatalf("expected FunctionCall part, got %+v", p)
				}
				gotSigs = append(gotSigs, p.ThoughtSignature)
			}
			if !slices.Equal(gotSigs, tc.wantCallSigs) {
				t.Errorf("functionCall signatures = %q, want %q", gotSigs, tc.wantCallSigs)
			}
		})
	}
}

func TestTranslateRequest_MultiTurnMissingThoughtSignatureFallback(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "vertex_ai/gemini-3-flash",
		Messages: []models.Message{
			{Role: "user", Content: mustJSON("Check weather and time.")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "toolu_turn1_a",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "get_weather",
							Arguments: `{"city":"Paris"}`,
						},
					},
					{
						ID:   "toolu_turn1_b",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "get_time",
							Arguments: `{"tz":"UTC"}`,
						},
					},
				},
			},
			{Role: "tool", ToolCallID: "toolu_turn1_a", Content: mustJSON("sunny")},
			{Role: "tool", ToolCallID: "toolu_turn1_b", Content: mustJSON("12:00")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "call_turn2_real::sig::sig-turn2",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "format_report",
							Arguments: `{}`,
						},
					},
				},
			},
			{Role: "tool", ToolCallID: "call_turn2_real::sig::sig-turn2", Content: mustJSON("done")},
		},
	}

	gr, model, _ := translateRequest(req)
	if model != "gemini-3-flash" {
		t.Errorf("model = %q, want %q", model, "gemini-3-flash")
	}

	var sigs []string
	var respNames []string
	for _, c := range gr.Contents {
		for _, p := range c.Parts {
			if p.FunctionCall != nil {
				sigs = append(sigs, p.ThoughtSignature)
			}
			if p.FunctionResponse != nil {
				respNames = append(respNames, p.FunctionResponse.Name)
			}
		}
	}

	wantSigs := []string{dummyThoughtSignature, "", "sig-turn2"}
	if !slices.Equal(sigs, wantSigs) {
		t.Errorf("functionCall signatures = %q, want %q", sigs, wantSigs)
	}
	wantNames := []string{"get_weather", "get_time", "format_report"}
	if !slices.Equal(respNames, wantNames) {
		t.Errorf("functionResponse names = %q, want %q", respNames, wantNames)
	}
}

func TestTranslateResponse_PrecedingThoughtPartSignatureCarriedToFunctionCall(t *testing.T) {
	t.Run("thought part signature attaches to first parallel call only", func(t *testing.T) {
		resp := &geminiResponse{
			Candidates: []geminiCandidate{{
				Content: geminiContent{
					Role: "model",
					Parts: []geminiPart{
						{Thought: true, Text: "planning tools", ThoughtSignature: "sig-from-thought"},
						{FunctionCall: &geminiFunctionCall{Name: "get_weather", Args: json.RawMessage(`{"city":"Paris"}`)}},
						{FunctionCall: &geminiFunctionCall{Name: "get_time", Args: json.RawMessage(`{"tz":"UTC"}`)}},
					},
				},
				FinishReason: "STOP",
			}},
		}

		out := translateResponse(resp, "gemini-3-flash")
		msg := out.Choices[0].Message
		if msg.ReasoningContent != "planning tools" {
			t.Errorf("ReasoningContent = %q, want %q", msg.ReasoningContent, "planning tools")
		}
		if len(msg.ToolCalls) != 2 {
			t.Fatalf("ToolCalls length = %d, want 2", len(msg.ToolCalls))
		}
		if got := toolCallIDSignature(msg.ToolCalls[0].ID); got != "sig-from-thought" {
			t.Errorf("ToolCalls[0] signature = %q, want %q", got, "sig-from-thought")
		}
		if got := toolCallIDSignature(msg.ToolCalls[1].ID); got != "" {
			t.Errorf("ToolCalls[1] signature = %q, want empty", got)
		}

		// Round-trip back into translateRequest to confirm the signature survives.
		gr, _, _ := translateRequest(&models.ChatCompletionRequest{
			Model: "gemini-3-flash",
			Messages: []models.Message{
				{Role: "user", Content: mustJSON("go")},
				msg,
				{Role: "tool", ToolCallID: msg.ToolCalls[0].ID, Content: mustJSON("sunny")},
				{Role: "tool", ToolCallID: msg.ToolCalls[1].ID, Content: mustJSON("12:00")},
			},
		})
		var gotSigs []string
		for _, p := range gr.Contents[1].Parts {
			if p.FunctionCall != nil {
				gotSigs = append(gotSigs, p.ThoughtSignature)
			}
		}
		if want := []string{"sig-from-thought", ""}; !slices.Equal(gotSigs, want) {
			t.Errorf("round-trip signatures = %q, want %q", gotSigs, want)
		}
	})

	t.Run("functionCall signature overrides preceding thought signature", func(t *testing.T) {
		resp := &geminiResponse{
			Candidates: []geminiCandidate{{
				Content: geminiContent{
					Role: "model",
					Parts: []geminiPart{
						{Thought: true, Text: "planning", ThoughtSignature: "sig-thought"},
						{ThoughtSignature: "sig-call", FunctionCall: &geminiFunctionCall{Name: "f1", Args: json.RawMessage(`{}`)}},
						{FunctionCall: &geminiFunctionCall{Name: "f2", Args: json.RawMessage(`{}`)}},
					},
				},
				FinishReason: "STOP",
			}},
		}

		calls := translateResponse(resp, "gemini-3-flash").Choices[0].Message.ToolCalls
		if len(calls) != 2 {
			t.Fatalf("ToolCalls length = %d, want 2", len(calls))
		}
		if got := toolCallIDSignature(calls[0].ID); got != "sig-call" {
			t.Errorf("calls[0] signature = %q, want %q", got, "sig-call")
		}
		if got := toolCallIDSignature(calls[1].ID); got != "" {
			t.Errorf("calls[1] signature = %q, want empty", got)
		}
	})

	t.Run("non-thought text part signature attaches to following functionCall", func(t *testing.T) {
		resp := &geminiResponse{
			Candidates: []geminiCandidate{{
				Content: geminiContent{
					Role: "model",
					Parts: []geminiPart{
						{Text: "Let me look that up.", ThoughtSignature: "sig-text"},
						{FunctionCall: &geminiFunctionCall{Name: "lookup", Args: json.RawMessage(`{}`)}},
					},
				},
				FinishReason: "STOP",
			}},
		}

		calls := translateResponse(resp, "gemini-3-flash").Choices[0].Message.ToolCalls
		if len(calls) != 1 {
			t.Fatalf("ToolCalls length = %d, want 1", len(calls))
		}
		if got := toolCallIDSignature(calls[0].ID); got != "sig-text" {
			t.Errorf("calls[0] signature = %q, want %q", got, "sig-text")
		}
	})
}

func TestParseStreamData_PrecedingChunkSignatureCarriedToFunctionCall(t *testing.T) {
	cases := []struct {
		name     string
		chunks   []string
		wantSigs []string
	}{
		{
			name: "thought chunk with text carries signature to first parallel call chunk",
			chunks: []string{
				`{"candidates":[{"content":{"role":"model","parts":[{"thought":true,"text":"thinking","thoughtSignature":"sig-stream-1"}]}}]}`,
				`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f1","args":{}}}]}}]}`,
				`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f2","args":{}}}]}}]}`,
			},
			wantSigs: []string{"sig-stream-1", ""},
		},
		{
			name: "empty-text thought chunk carries signature to functionCall chunk",
			chunks: []string{
				`{"candidates":[{"content":{"role":"model","parts":[{"thought":true,"thoughtSignature":"sig-empty-thought"}]}}]}`,
				`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f1","args":{"q":"go"}}}]}}]}`,
			},
			wantSigs: []string{"sig-empty-thought"},
		},
		{
			name: "functionCall signature overrides preceding chunk signature and clears pending",
			chunks: []string{
				`{"candidates":[{"content":{"role":"model","parts":[{"thought":true,"thoughtSignature":"sig-earlier"}]}}]}`,
				`{"candidates":[{"content":{"role":"model","parts":[{"thoughtSignature":"sig-own","functionCall":{"name":"f1","args":{}}}]}}]}`,
				`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f2","args":{}}}]}}]}`,
			},
			wantSigs: []string{"sig-own", ""},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			state := newStreamState("gemini-3-flash")
			var deltas []models.ToolCallDelta
			for _, data := range tc.chunks {
				chunk, err := state.parseStreamData(data)
				if err != nil {
					t.Fatalf("parseStreamData: %v", err)
				}
				deltas = append(deltas, chunk.Choices[0].Delta.ToolCalls...)
			}

			if len(deltas) != len(tc.wantSigs) {
				t.Fatalf("tool call deltas = %d, want %d", len(deltas), len(tc.wantSigs))
			}

			var toolCalls []models.ToolCall
			for i, d := range deltas {
				if got := toolCallIDSignature(d.ID); got != tc.wantSigs[i] {
					t.Errorf("delta[%d] signature = %q, want %q", i, got, tc.wantSigs[i])
				}
				toolCalls = append(toolCalls, models.ToolCall{
					ID:   d.ID,
					Type: d.Type,
					Function: models.FunctionCall{
						Name:      d.Function.Name,
						Arguments: d.Function.Arguments,
					},
				})
			}

			// Verify follow-up translateRequest preserves the recovered signatures.
			gr, _, _ := translateRequest(&models.ChatCompletionRequest{
				Model: "gemini-3-flash",
				Messages: []models.Message{
					{Role: "user", Content: mustJSON("go")},
					{Role: "assistant", ToolCalls: toolCalls},
				},
			})
			var gotRoundTrip []string
			for _, p := range gr.Contents[1].Parts {
				if p.FunctionCall != nil {
					gotRoundTrip = append(gotRoundTrip, p.ThoughtSignature)
				}
			}
			if !slices.Equal(gotRoundTrip, tc.wantSigs) {
				t.Errorf("round-trip signatures = %q, want %q", gotRoundTrip, tc.wantSigs)
			}
		})
	}
}

func TestIntegration_ChatCompletionAndStreamSendDummyThoughtSignatureWhenMissing(t *testing.T) {
	var (
		mu         sync.Mutex
		captured   []geminiRequest
		captureErr error
	)

	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			mu.Lock()
			if captureErr == nil {
				captureErr = err
			}
			mu.Unlock()
			http.Error(w, "read failed", http.StatusInternalServerError)
			return
		}
		var gr geminiRequest
		if err := json.Unmarshal(body, &gr); err != nil {
			mu.Lock()
			if captureErr == nil {
				captureErr = err
			}
			mu.Unlock()
			http.Error(w, "unmarshal failed", http.StatusBadRequest)
			return
		}
		mu.Lock()
		captured = append(captured, gr)
		mu.Unlock()

		const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"72F in Paris"}]},"finishReason":"STOP"}]}`
		if r.URL.Query().Get("alt") == "sse" {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: " + reply + "\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(reply))
	}))
	defer server.Close()

	p := newTestProvider(t, server.URL)
	req := &models.ChatCompletionRequest{
		Model: "vertex_ai/gemini-3-flash",
		Messages: []models.Message{
			{Role: "user", Content: mustJSON("Weather in Paris?")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "call_without_sig",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "get_weather",
							Arguments: `{"city":"Paris"}`,
						},
					},
				},
			},
			{Role: "tool", ToolCallID: "call_without_sig", Content: mustJSON("72F")},
		},
	}

	if _, err := p.ChatCompletion(context.Background(), req); err != nil {
		t.Fatalf("ChatCompletion() error = %v", err)
	}

	streamReq := *req
	streamReq.Stream = true
	chunks, errs := p.StreamChatCompletion(context.Background(), &streamReq)
	for range chunks {
	}
	for err := range errs {
		if err != nil {
			t.Fatalf("StreamChatCompletion() error = %v", err)
		}
	}

	mu.Lock()
	defer mu.Unlock()
	if captureErr != nil {
		t.Fatalf("handler capture error = %v", captureErr)
	}
	if len(captured) != 2 {
		t.Fatalf("captured requests = %d, want 2", len(captured))
	}
	for i, gr := range captured {
		if len(gr.Contents) < 2 || len(gr.Contents[1].Parts) != 1 {
			t.Fatalf("request %d contents = %+v", i, gr.Contents)
		}
		got := gr.Contents[1].Parts[0].ThoughtSignature
		if got != dummyThoughtSignature {
			t.Errorf("request %d ThoughtSignature = %q, want %q", i, got, dummyThoughtSignature)
		}
	}
}

func TestTranslateRequest_ExtraContentParallelAndMalformed(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "vertex_ai/gemini-3-flash",
		Messages: []models.Message{
			{Role: "user", Content: mustJSON("run tools")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:           "call_0_malformed",
						Type:         "function",
						ExtraContent: json.RawMessage(`{not valid json`),
						Function:     models.FunctionCall{Name: "a", Arguments: `{}`},
					},
					{
						ID:           "call_1_extra",
						Type:         "function",
						ExtraContent: json.RawMessage(`{"google":{"thought_signature":"sig-from-extra-1"}}`),
						Function:     models.FunctionCall{Name: "b", Arguments: `{}`},
					},
				},
			},
			{Role: "tool", ToolCallID: "call_0_malformed", Content: mustJSON("ok")},
			{Role: "tool", ToolCallID: "call_1_extra", Content: mustJSON("ok")},
		},
	}
	gr, _, _ := translateRequest(req)
	var sigs []string
	for _, p := range gr.Contents[1].Parts {
		if p.FunctionCall != nil {
			sigs = append(sigs, p.ThoughtSignature)
		}
	}
	want := []string{dummyThoughtSignature, "sig-from-extra-1"}
	if !slices.Equal(sigs, want) {
		t.Errorf("parallel extra_content signatures = %q, want %q", sigs, want)
	}
}
