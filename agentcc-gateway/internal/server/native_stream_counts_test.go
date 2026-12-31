package server

import (
	"context"
	"fmt"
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

// recordedCounts is what a call is recorded with when its provider streams body, and what
// the client got. With cut the connection breaks at the end of body.
func recordedCounts(t *testing.T, format, body string, cut bool) (usage *models.Usage, charge any, answer string) {
	t.Helper()
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			_, _ = io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, body)
		w.(http.Flusher).Flush()
		if cut {
			panic(http.ErrAbortHandler)
		}
	}))
	defer vendor.Close()
	cfg := config.DefaultConfig()
	cfg.Providers["vendor"] = config.ProviderConfig{BaseURL: vendor.URL, APIFormat: format, APIKey: "test-key", Models: []string{"some-model"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	db := modeldb.New(map[string]*modeldb.ModelInfo{"some-model": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, nil)
	capture := &countsCapture{}
	srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	route := streamRoute{path: "/v1/messages", body: `{"model":"some-model","stream":true,"max_tokens":600,"messages":[{"role":"user","content":"hi"}]}`}
	if format == "gemini" {
		route = streamRoute{path: "/v1beta/models/some-model:streamGenerateContent?alt=sse", body: `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", route, nil))
	return capture.usage.Load(), capture.charge.Load(), w.Body.String()
}

// A native stream is recorded with the last token counts that it reported.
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
		{"Gemini, an event without its end", genai, text + picture, true},
		{"Gemini, an event that the reader refuses", genai, text + `data: {"candidates":[` + strings.Repeat("{},", 600_000) + `{}],"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":9}}` + "\n\n", true},
		{"Gemini, the last event has a picture and the counts", genai, earlyText + picture + counts, false},
		{"Gemini, the only event has a picture and the counts", genai, picture + counts, false},
		{"Gemini, the last event has a picture and no counts", genai, text + picture + `,"finishReason":"STOP"}]}` + "\n\n", false},
		{"Messages, an event after the counts", messages, start + delta + block + "\n\n" + stop, false},
		{"Messages, an event without its end", messages, start + delta + block, true},
		{"Messages, the event with the counts", messages, start + strings.Replace(delta, `"stop_sequence":null`, `"stop_sequence":null,"container":"LARGE"`, 1) + stop, false},
		{"Messages, the first event", messages, strings.Replace(start, `"id":"m"`, `"id":"m","container":"LARGE"`, 1) + delta + stop, false},
	} {
		for size, large := range map[string]string{"small": strings.Repeat("A", 1<<10), "large": strings.Repeat("A", 40<<10)} {
			t.Run(tc.name+"/"+size, func(t *testing.T) {
				usage, charge, answer := recordedCounts(t, tc.format, strings.Replace(tc.body, "LARGE", large, 1), tc.cut)
				if failed := strings.Contains(answer, `"error"`); failed != tc.cut {
					t.Errorf("the client got an error: %v, want %v", failed, tc.cut)
				}
				if usage == nil {
					t.Fatalf("no usage, cost %q", charge)
				}
				if usage.PromptTokens != 1000 || usage.CompletionTokens != 500 || usage.Estimated || charge != "0.002000" {
					t.Errorf("recorded %d and %d tokens, estimated %v, cost %q, want 1000 and 500 as reported, cost 0.002000", usage.PromptTokens, usage.CompletionTokens, usage.Estimated, charge)
				}
			})
		}
	}
}

// Text that a native stream sends after its last output count is estimated and added.
func TestANativeStreamAddsTheTextAfterItsLastCounts(t *testing.T) {
	const (
		gemini, messages = "gemini", "anthropic"
		counts           = `"promptTokenCount":1000,"candidatesTokenCount":5,"totalTokenCount":1005`
	)
	// say is a Gemini event with 40 letters of text, 10 tokens as an estimate.
	say := func(part, usage string) string {
		if usage != "" {
			usage = `,"usageMetadata":{` + usage + `}`
		}
		return `data: {"candidates":[{"content":{"role":"model","parts":[{` + part + `"text":"` + strings.Repeat("a", 40) + `"}]}}]` + usage + "}\n\n"
	}
	delta := func(usage string) string {
		return "event: message_delta\n" + `data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}` + usage + "}\n\n"
	}
	const (
		start = "event: message_start\n" + `data: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"some-model","content":[],"usage":{"input_tokens":1000,"output_tokens":1}}}` + "\n\n"
		stop  = "event: message_stop\n" + `data: {"type":"message_stop"}` + "\n\n"
	)
	block := "event: content_block_delta\n" + `data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"` + strings.Repeat("a", 40) + `"}}` + "\n\n"
	finish := `data: {"candidates":[{"content":{"role":"model","parts":[{"text":""}]},"finishReason":"STOP"}]}` + "\n\n"
	for _, tc := range []struct {
		name, format, first, text, end string
		output                         int  // that the stream states
		noInput                        bool // none is stated
	}{
		{"Gemini, all counts first", gemini, say("", counts), say("", ""), finish, 5, false},
		{"Gemini, all counts twice", gemini, say("", counts) + say("", "") + say("", strings.Replace(counts, `Count":5`, `Count":25`, 1)), say("", ""), finish, 25, false},
		{"Gemini, the input first", gemini, `data: {"usageMetadata":{"promptTokenCount":1000,"totalTokenCount":1000}}` + "\n\n", say("", ""), finish, 0, false},
		{"Gemini, the input in each event", gemini, "", say("", `"promptTokenCount":1000`), finish, 0, false},
		{"Gemini, no count in each event", gemini, "", say("", `"trafficType":"ON_DEMAND"`), finish, 0, true},
		{"Gemini, all counts, then none in each event", gemini, say("", counts), say("", `"trafficType":"ON_DEMAND"`), finish, 5, false},
		{"Gemini, the thoughts counted with each text", gemini, say(`"thought":true,`, ""), say("", `"promptTokenCount":1000,"thoughtsTokenCount":7`), finish, 7, false},
		{"Gemini, calls of functions", gemini, say("", counts), `data: {"candidates":[{"content":{"role":"model","parts":[{"thought":true,"functionCall":{"name":"f","args":{"a":"` + strings.Repeat("a", 12) + `"}}}]}}]}` + "\n\n", finish, 5, false},
		{"Messages, text after the counts", messages, start + block + delta(`,"usage":{"output_tokens":500}`), block, stop, 500, false},
		{"Messages, a message_delta without counts", messages, start, block, delta("") + stop, 0, false},
	} {
		for _, events := range []int{3, 300} {
			for name, cut := range map[string]bool{"whole": false, "broken off": true} {
				t.Run(fmt.Sprintf("%s/%d texts/%s", tc.name, events, name), func(t *testing.T) {
					body := tc.first + strings.Repeat(tc.text, events)
					if !cut {
						body += tc.end
					}
					usage, charge, _ := recordedCounts(t, tc.format, body, cut)
					if usage == nil {
						t.Fatalf("no usage, cost %q", charge)
					}
					output := tc.output + 10*events
					if usage.CompletionTokens != output || !usage.Estimated || usage.TotalTokens != usage.PromptTokens+output {
						t.Errorf("recorded %d tokens of output, %d in all, estimated %v, want %d as an estimate", usage.CompletionTokens, usage.TotalTokens, usage.Estimated, output)
					}
					if !tc.noInput && usage.PromptTokens != 1000 {
						t.Errorf("recorded %d tokens of input, want 1000 as reported", usage.PromptTokens)
					}
					if want := fmt.Sprintf("%.6f", float64(usage.PromptTokens+2*output)/1e6); charge != want {
						t.Errorf("cost %q, want %s", charge, want)
					}
				})
			}
		}
	}
}

// A Messages call with an estimated output keeps the cache counts of its input.
func TestAnEstimatedMessagesCallKeepsItsCacheCounts(t *testing.T) {
	body := "event: message_start\n" + `data: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"some-model","content":[],"usage":{"input_tokens":500,"cache_read_input_tokens":300,"cache_creation_input_tokens":200,"cache_creation":{"ephemeral_5m_input_tokens":50,"ephemeral_1h_input_tokens":150},"output_tokens":1}}}` + "\n\n" +
		"event: content_block_delta\n" + `data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"` + strings.Repeat("a", 40) + `"}}` + "\n\n"
	usage, _, _ := recordedCounts(t, "anthropic", body, true)
	if usage == nil || usage.PromptTokens != 1000 || usage.CompletionTokens != 10 || !usage.Estimated {
		t.Fatalf("recorded %+v, want 1000 and 10 tokens as an estimate", usage)
	}
	if d := usage.PromptDetails; d.CachedTokens != 300 || d.CacheWriteTokens != 200 || usage.CacheCreation == nil {
		t.Errorf("recorded %+v and %+v of the cache, want 300 read and 200 written", d, usage.CacheCreation)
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
