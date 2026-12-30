package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// countsCapture keeps the usage that a call is recorded with.
type countsCapture struct {
	chargeCapture
	usage atomic.Pointer[models.Usage]
}

func (p *countsCapture) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Response != nil && rc.Response.Usage != nil {
		usage := *rc.Response.Usage
		p.usage.Store(&usage)
	}
	return p.chargeCapture.ProcessResponse(ctx, rc)
}

// A native stream is recorded with the last token counts that it reported, whatever the
// size of the event that has them, or of one that comes after them.
func TestANativeStreamKeepsItsLastCounts(t *testing.T) {
	const (
		// Gemini's own stream.
		text      = `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"half an"}]}}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":500,"totalTokenCount":1500}}` + "\n\n"
		earlyText = `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"half an"}]}}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":7,"totalTokenCount":1007}}` + "\n\n"
		picture   = `data: {"candidates":[{"content":{"role":"model","parts":[{"inlineData":{"mimeType":"image/png","data":"LARGE"}}]}`
		counts    = `,"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":500,"totalTokenCount":1500}}` + "\n\n"
		// Anthropic's own stream.
		start = "event: message_start\n" + `data: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"some-model","content":[],"usage":{"input_tokens":1000,"output_tokens":1}}}` + "\n\n" +
			"event: content_block_start\n" + `data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}` + "\n\n" +
			"event: content_block_delta\n" + `data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"half an"}}` + "\n\n"
		delta = "event: message_delta\n" + `data: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":500}}` + "\n\n"
		block = "event: content_block_start\n" + `data: {"type":"content_block_start","index":1,"content_block":{"type":"web_search_tool_result","tool_use_id":"t","content":[{"type":"web_search_result","title":"a","url":"https://example.com","encrypted_content":"LARGE"}]}}`
		stop  = "event: message_stop\n" + `data: {"type":"message_stop"}` + "\n\n"
	)
	const genai, messages = "gemini", "anthropic"
	for _, tc := range []struct {
		name, format, body string
		cut                bool // the connection breaks at the end of body
	}{
		{"Gemini, the stream breaks in the event after the counts", genai, text + picture, true},
		{"Gemini, the last event has a picture and the counts", genai, earlyText + picture + counts, false},
		{"Gemini, the only event has a picture and the counts", genai, picture + counts, false},
		{"Gemini, the last event has a picture and no counts", genai, text + picture + `,"finishReason":"STOP"}]}` + "\n\n", false},
		{"Messages, an event after the counts", messages, start + delta + block + "\n\n" + stop, false},
		{"Messages, the stream breaks in the event after the counts", messages, start + delta + block, true},
		{"Messages, the event with the counts", messages, start + strings.Replace(delta, `"stop_sequence":null`, `"stop_sequence":null,"container":"LARGE"`, 1) + stop, false},
		{"Messages, the first event", messages, strings.Replace(start, `"id":"m"`, `"id":"m","container":"LARGE"`, 1) + delta + stop, false},
	} {
		for size, large := range map[string]string{"small": strings.Repeat("A", 1<<10), "large": strings.Repeat("A", 40<<10)} {
			t.Run(tc.name+"/"+size, func(t *testing.T) {
				vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						_, _ = io.WriteString(w, `{"data":[]}`)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = io.WriteString(w, strings.Replace(tc.body, "LARGE", large, 1))
					w.(http.Flusher).Flush()
					if tc.cut {
						panic(http.ErrAbortHandler)
					}
				}))
				defer vendor.Close()
				cfg := config.DefaultConfig()
				cfg.Providers["vendor"] = config.ProviderConfig{BaseURL: vendor.URL, APIFormat: tc.format, APIKey: "test-key", Models: []string{"some-model"}}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				db := modeldb.New(map[string]*modeldb.ModelInfo{"some-model": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, nil)
				capture := &countsCapture{}
				srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
				srv.ready.Store(true)
				route := streamRoute{path: "/v1/messages", body: `{"model":"some-model","stream":true,"max_tokens":600,"messages":[{"role":"user","content":"hi"}]}`}
				if tc.format == genai {
					route = streamRoute{path: "/v1beta/models/some-model:streamGenerateContent?alt=sse", body: `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", route, nil))
				if failed := strings.Contains(w.Body.String(), `"error"`); failed != tc.cut {
					t.Errorf("the client got an error: %v, want %v", failed, tc.cut)
				}
				usage, charge := capture.usage.Load(), capture.charge.Load()
				if usage == nil {
					t.Fatalf("the call is recorded without counts, cost %q", charge)
				}
				if usage.PromptTokens != 1000 || usage.CompletionTokens != 500 || usage.Estimated || charge != "0.002000" {
					t.Errorf("recorded %d and %d tokens, estimated %v, cost %q, want 1000 and 500 as reported, cost 0.002000", usage.PromptTokens, usage.CompletionTokens, usage.Estimated, charge)
				}
			})
		}
	}
}

// A Gemini stream without any counts is priced on an estimate from all of its text.
func TestAGeminiStreamWithoutCountsIsEstimatedFromAllItsText(t *testing.T) {
	event := `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"` + strings.Repeat("a", 400) + `"}]}}]}` + "\n\n"
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Provider, rc.Model, rc.IsStream = "native", "some-model", true
	h := &Handlers{engine: pipeline.NewEngine()}
	h.handleGenAIStream(context.Background(), httptest.NewRecorder(), rc, upstreamErrorProvider{status: http.StatusOK, body: strings.Repeat(event, 3) +
		`data: {"candidates":[{"content":{"role":"model","parts":[{"text":""}]},"finishReason":"STOP"}]}` + "\n\n"}, "some-model", genaiView(genaiNativeRoute.body, "some-model", true), nil)
	if rc.Metadata["output_tokens"] != "300" || rc.Metadata["usage_estimated"] != "true" {
		t.Errorf("recorded %s tokens of output, estimated %q, want 300 for 1,200 letters, as an estimate", rc.Metadata["output_tokens"], rc.Metadata["usage_estimated"])
	}
}
