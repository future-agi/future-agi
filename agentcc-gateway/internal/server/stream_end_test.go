package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// The chat and Responses routes the stream-end tests stream on, beside the
// Anthropic Messages routes (nativeRoute, translatedRoute).
var (
	chatRoute      = streamRoute{"chat", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	responsesRoute = streamRoute{"responses", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`}

	// The line's adapters report usage the public ones do not: Claude's
	// message_start carries its prompt (output pending), and every Gemini
	// chunk carries an empty report with its model version. Neither is the
	// output count, so a stream cut before it is still estimated.
	claudeChatRoute     = streamRoute{"chat claude", "/v1/chat/completions", `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	geminiChatRoute     = streamRoute{"chat gemini", "/v1/chat/completions", `{"model":"gemini-3.7-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	geminiMessagesRoute = streamRoute{"messages gemini", "/v1/messages", `{"model":"gemini-3.7-flash","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`}
)

// A stream cut before its usage arrives has still spent tokens, which the
// provider bills. It used to be logged with none on chat and Responses, and
// with input only on /v1/messages; it is now priced from its prompt and the
// output relayed, and marked as an estimate.
//
// Ported from public 8eff1485. The prompts are the line's estimates: chat's
// and a translated Messages request's are billing.EstimateInputTokens over
// the chat request, as the hold estimates it (billing.EstimateUsage), and a
// Responses request's is the same over its body read in the chat shape
// (estimatedResponsesStreamUsage), where public counted characters.
func TestStreamCutShortIsPricedFromItsOutput(t *testing.T) {
	promptOf := func(model string) int {
		return billing.EstimateInputTokens(&models.ChatCompletionRequest{
			Model:    model,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
	}
	hiPrompt, geminiPrompt := promptOf("gpt-4o"), promptOf("gemini-3.7-flash")
	responsesReq, reason := requestview.Responses([]byte(responsesRoute.body)).ChatRequest(context.Background())
	if reason != "" {
		t.Fatalf("set-up: reading the Responses body: %s", reason)
	}
	responsesPrompt := billing.EstimateInputTokens(responsesReq)
	if hiPrompt == 0 || responsesPrompt == 0 || geminiPrompt == 0 {
		t.Fatalf("set-up: prompt estimates %d (chat), %d (Responses) and %d (Gemini), want all above 0", hiPrompt, responsesPrompt, geminiPrompt)
	}
	cut := map[string]models.Usage{
		chatRoute.name:       {PromptTokens: hiPrompt, CompletionTokens: 1}, // "hi"
		translatedRoute.name: {PromptTokens: hiPrompt, CompletionTokens: 1},
		nativeRoute.name:     {PromptTokens: 5, CompletionTokens: 3},               // input from message_start, "hello there"
		responsesRoute.name:  {PromptTokens: responsesPrompt, CompletionTokens: 1}, // input "hi"
		// The prompt message_start measured, and "hello there".
		claudeChatRoute.name:     {PromptTokens: 5, CompletionTokens: 3},
		geminiChatRoute.name:     {PromptTokens: geminiPrompt, CompletionTokens: 1}, // "hi"
		geminiMessagesRoute.name: {PromptTokens: geminiPrompt, CompletionTokens: 1},
		completionsRoute.name:    {PromptTokens: hiPrompt, CompletionTokens: 1}, // "hi"
	}
	finished := map[string]models.Usage{
		chatRoute.name:           {PromptTokens: 5, CompletionTokens: 2},
		translatedRoute.name:     {PromptTokens: 5, CompletionTokens: 2},
		nativeRoute.name:         {PromptTokens: 5, CompletionTokens: 2},
		responsesRoute.name:      {PromptTokens: 11, CompletionTokens: 7},
		claudeChatRoute.name:     {PromptTokens: 5, CompletionTokens: 2},
		geminiChatRoute.name:     {PromptTokens: 4, CompletionTokens: 2},
		geminiMessagesRoute.name: {PromptTokens: 4, CompletionTokens: 2},
		completionsRoute.name:    {PromptTokens: 5, CompletionTokens: 2},
	}
	for _, route := range []streamRoute{chatRoute, translatedRoute, nativeRoute, responsesRoute, claudeChatRoute, geminiChatRoute, geminiMessagesRoute, completionsRoute} {
		for _, tc := range []struct {
			end       upstreamEnd
			want      models.Usage
			estimated bool
		}{
			{upstreamStalls, cut[route.name], true},
			{upstreamFinishes, finished[route.name], false},
		} {
			name := route.name + " finished"
			if tc.estimated {
				name = route.name + " cut at its deadline"
			}
			t.Run(name, func(t *testing.T) {
				capture := &capturePlugin{}
				upstream, _ := streamingUpstream(t, tc.end)
				gateway := streamingGateway(t, upstream.URL, capture)

				postStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "300ms"})

				got := capture.usage.Load()
				if got == nil {
					t.Fatal("no usage recorded, want the request priced")
				}
				if got.PromptTokens != tc.want.PromptTokens || got.CompletionTokens != tc.want.CompletionTokens {
					t.Errorf("usage = %d in / %d out, want %d / %d",
						got.PromptTokens, got.CompletionTokens, tc.want.PromptTokens, tc.want.CompletionTokens)
				}
				if capture.estimated.Load() != tc.estimated {
					t.Errorf("usage_estimated = %v, want %v", capture.estimated.Load(), tc.estimated)
				}
			})
		}
	}
}

// A stream that its caller leaves is priced the same way: the provider bills
// what it had sent.
func TestStreamItsCallerLeavesIsPricedFromItsOutput(t *testing.T) {
	for _, route := range []streamRoute{chatRoute, translatedRoute, nativeRoute, responsesRoute, claudeChatRoute, completionsRoute} {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, upstreamStalls)
			gateway := streamingGateway(t, upstream.URL, capture)

			ctx, leave := context.WithCancel(context.Background())
			defer leave()
			resp, err := http.DefaultClient.Do(streamRequest(t, gateway, route, nil).WithContext(ctx))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			var got strings.Builder
			for buf := make([]byte, 4096); !strings.Contains(got.String(), "hi") && !strings.Contains(got.String(), "hello there"); {
				n, err := resp.Body.Read(buf)
				got.Write(buf[:n])
				if err != nil {
					t.Fatalf("the stream ended before its first words: %v\n%s", err, got.String())
				}
			}
			leave()

			for end := time.Now().Add(10 * time.Second); capture.runs.Load() == 0; time.Sleep(5 * time.Millisecond) {
				if time.Now().After(end) {
					t.Fatal("the request did not end after its caller had left")
				}
			}
			usage := capture.usage.Load()
			if usage == nil || usage.PromptTokens == 0 || usage.CompletionTokens == 0 {
				t.Fatalf("usage = %+v, want the prompt and what had arrived", usage)
			}
			if !capture.estimated.Load() {
				t.Error("usage_estimated is not set")
			}
		})
	}
}

// A provider that sends no usage is no reason to count nothing: the stream is
// priced on the estimate, and a caller that asked for usage gets it.
func TestStreamWithoutUsageIsPricedFromItsOutput(t *testing.T) {
	const answer = "Hello! How can I help you?" // startMockOpenAI's stream, with no usage chunk
	for _, route := range []streamRoute{
		{"chat", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"stream_options":{"include_usage":true},"messages":[{"role":"user","content":"hello there"}]}`},
		{"completions", "/v1/completions", `{"model":"gpt-4o","stream":true,"stream_options":{"include_usage":true},"prompt":"hello there"}`},
	} {
		t.Run(route.name, func(t *testing.T) {
			mock := startMockOpenAI(t)
			t.Cleanup(mock.Close)
			mdb, probe := testModelDBPtr(), &costProbe{}
			_, body := postStream(t, streamingGateway(t, mock.URL, costplugin.New(true, mdb.Load, nil, nil), probe), route, nil)

			run, output := probe.last(t, 1), (len(answer)+3)/4
			if run.usage == nil || run.usage.PromptTokens == 0 || run.usage.CompletionTokens != output {
				t.Fatalf("usage = %+v, want the prompt and %d output tokens", run.usage, output)
			}
			if run.usageEstimated != "true" || run.cost == "" {
				t.Errorf("usage_estimated %q, cost %q, want a marked estimate with its cost", run.usageEstimated, run.cost)
			}
			if want := fmt.Sprintf(`"completion_tokens":%d`, output); strings.Count(body, want) != 1 {
				t.Errorf("the stream does not end with the usage it is priced on (%s):\n%s", want, body)
			}
		})
	}
}

// Each dialect's relayed output is counted: an Anthropic Messages stream's
// content_block_delta text, tool-input JSON and thinking; a Responses
// stream's string deltas; a chat chunk's content, reasoning and tool-call
// arguments.
//
// Ported from public 8eff1485, whose one counter took every dialect. The
// line counts the native streams' bytes with responsesStreamOutput (blocks
// for Anthropic Messages) and chat chunks with streamedOutput, so the same
// events go to the counter of their dialect, and the total is public's.
func TestStreamedCharsCountsEachDialectsDeltas(t *testing.T) {
	native := responsesStreamOutput{blocks: true}
	native.Write([]byte("event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"abc\"}}\n\n" +
		"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"a\\\":1}\"}}\n\n" +
		"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":2,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"hm\"}}\n\n"))
	var responses responsesStreamOutput
	responses.Write([]byte("event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"four\"}\n\n" +
		"event: response.function_call_arguments.delta\ndata: {\"type\":\"response.function_call_arguments.delta\",\"delta\":\"{}\"}\n\n"))
	var chat streamedOutput
	text, reasoning := "xy", "z"
	chat.observe(models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{
		Content:          &text,
		ReasoningContent: &reasoning,
		ToolCalls:        []models.ToolCallDelta{{Function: &models.FunctionCallDelta{Arguments: "[1]"}}},
	}}}})
	if native.chars != 3+7+2 || responses.chars != 4+2 || chat.chars != 2+1+3 {
		t.Errorf("counted %d (Messages), %d (Responses), %d (chat), want %d, %d, %d",
			native.chars, responses.chars, chat.chars, 3+7+2, 4+2, 2+1+3)
	}
	if n, want := native.chars+responses.chars+chat.chars, 3+7+2+4+2+2+1+3; n != want {
		t.Errorf("streamedChars = %d, want %d", n, want)
	}
}

// The routes and helpers the stream-end tests below stream on, as production
// has them beside chatRoute, nativeRoute, translatedRoute and responsesRoute.
var (
	completionsRoute     = streamRoute{"completions", "/v1/completions", `{"model":"gpt-4o","prompt":"hi","stream":true}`}
	genaiNativeRoute     = streamRoute{"genai native", "/v1beta/models/gemini-3.7-flash:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
	genaiTranslatedRoute = streamRoute{"genai translated", "/v1beta/models/gpt-4o:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
	speechRoute          = streamRoute{"speech", "/v1/audio/speech/stream", `{"model":"tts-1","input":"hello","voice":"alloy"}`}

	// Every route that streams: each must end a failed stream with an error.
	streamRoutes = []streamRoute{chatRoute, nativeRoute, translatedRoute, responsesRoute, completionsRoute, genaiNativeRoute, genaiTranslatedRoute, speechRoute}
	// The routes whose upstream stream is text events, which a cut can split.
	eventRoutes = []streamRoute{chatRoute, nativeRoute, translatedRoute, responsesRoute, completionsRoute, genaiNativeRoute, genaiTranslatedRoute}
)

// streamError is the error a stream ended with: its last event must be the
// error, whole and parseable, in whichever form its route uses — an OpenAI
// data line with an error object, or an error event.
func streamError(t *testing.T, body string) (code, message string) {
	t.Helper()
	frames := sseFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%s", body)
	}
	last := frames[len(frames)-1]
	var payload struct {
		Error struct {
			Type    string `json:"type"`
			Code    any    `json:"code"` // a string, or a number in a GenAI stream
			Status  string `json:"status"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil || payload.Error.Message == "" {
		t.Fatalf("stream did not end with a readable error event; last event %q %q:\n%s", last.event, last.data, body)
	}
	if strings.HasPrefix(last.data, `{"type":"error"`) && last.event != "error" {
		t.Fatalf("error payload sent without event: error, which the Anthropic SDK skips:\n%s", body)
	}
	if code, ok := payload.Error.Code.(string); ok && code != "" {
		return code, payload.Error.Message
	}
	if payload.Error.Status != "" {
		return payload.Error.Status, payload.Error.Message
	}
	return payload.Error.Type, payload.Error.Message
}

// A stream that reaches its deadline has already answered 200, so the error
// has to be inside it. Without one the client reads a cut stream as finished.
func TestStreamAtDeadlineEndsWithAnErrorEvent(t *testing.T) {
	for _, route := range streamRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, upstreamStalls)
			gateway := streamingGateway(t, upstream.URL, capture)

			resp, body := postStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "300ms"})

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want the 200 the stream started with", resp.StatusCode)
			}
			if code, message := streamError(t, body); !strings.Contains(message, "timed out") {
				t.Errorf("error = %s %q, want a timeout", code, message)
			}
			assertNotFinished(t, body)
			if got := capture.status.Load(); got != http.StatusGatewayTimeout {
				t.Errorf("request recorded as %d, want 504", got)
			}
		})
	}
}

// slowWriter keeps the handler busy writing, so the deadline lands while it
// is away from its select. Every channel is then ready at once when it comes
// back: the closed chunk channel must not read as a finished stream.
type slowWriter struct {
	*httptest.ResponseRecorder
}

func (w *slowWriter) Write(b []byte) (int, error) {
	time.Sleep(3 * time.Millisecond)
	return w.ResponseRecorder.Write(b)
}

func (w *slowWriter) Flush() {}

func TestStreamAtDeadlineWhileTheHandlerIsBusy(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamTrickles)
	srv := streamingServer(t, upstream.URL)

	for i := range 20 {
		w := &slowWriter{httptest.NewRecorder()}
		srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", chatRoute, map[string]string{"x-agentcc-timeout": "60ms"}))

		body := w.Body.String()
		assertNotFinished(t, body)
		if code, _ := streamError(t, body); code != models.ErrTypeGatewayTimeout {
			t.Fatalf("run %d: stream ended with %q, want a gateway timeout", i, code)
		}
	}
}

// An upstream that drops the connection is an upstream failure, wherever in
// the stream it happens, and must not be dressed up as a finished stream.
func TestStreamCutByTheUpstreamEndsWithAnErrorEvent(t *testing.T) {
	cuts := map[string]upstreamEnd{
		"between events":         upstreamDrops,
		"inside an event":        upstreamDropsMidEvent,
		"inside the final event": upstreamDropsInTerminal,
	}
	for cutName, cut := range cuts {
		routes := eventRoutes
		if cut == upstreamDrops {
			routes = streamRoutes
		}
		for _, route := range routes {
			t.Run(cutName+"/"+route.name, func(t *testing.T) {
				capture := &capturePlugin{}
				upstream, _ := streamingUpstream(t, cut)
				gateway := streamingGateway(t, upstream.URL, capture)

				_, body := postStream(t, gateway, route, nil)

				streamError(t, body)
				assertNotFinished(t, body)
				if got := capture.status.Load(); got < http.StatusBadGateway {
					t.Errorf("request recorded as %d, want an upstream failure", got)
				}
			})
		}
	}
}

// An error the upstream reports in its own stream reaches the client as the
