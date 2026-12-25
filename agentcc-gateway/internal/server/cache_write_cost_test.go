package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// A call that writes to the prompt cache costs the same on both of OpenAI's
// endpoints, for a caller of chat completions and of Messages, streamed or not.
func TestCacheWritesCostTheSameOverResponses(t *testing.T) {
	const (
		details   = `{"cached_tokens":4000,"cache_write_tokens":7000}`
		chatUsage = `{"prompt_tokens":12000,"prompt_tokens_details":` + details + `,"completion_tokens":500,"total_tokens":12500}`
		usage     = `{"input_tokens":12000,"input_tokens_details":` + details + `,"output_tokens":500,"total_tokens":12500}`
	)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		stream := bytes.Contains(raw, []byte(`"stream":true`))
		if stream {
			w.Header().Set("Content-Type", "text/event-stream")
		}
		final := `{"id":"resp_1","object":"response","status":"completed","model":"m","output":[{"id":"fc_1","type":"function_call","call_id":"call_1","name":"get_weather","arguments":"{}"}],"usage":` + usage + `}`
		switch {
		case r.URL.Path == "/v1/responses" && stream:
			fmt.Fprintf(w, "data: {\"type\":\"response.completed\",\"response\":%s}\n\n", final)
		case r.URL.Path == "/v1/responses":
			_, _ = io.WriteString(w, final)
		case stream:
			fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[],\"usage\":%s}\n\ndata: [DONE]\n\n", chatUsage)
		default:
			fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":%s}`, chatUsage)
		}
	}))
	t.Cleanup(upstream.Close)
	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	provider, err := openaiprov.New("openai", bridgeProviderConfig(upstream, false))
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("openai", provider, bridgeModels)
	db := testModelDBPtr()
	capture := &chargeCapture{}
	engine := pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db.Load() }, nil, nil), capture)
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, db, nil, nil)
	srv.ready.Store(true)
	t.Cleanup(srv.asyncWorker.Stop)

	send := func(t *testing.T, path, body string) (string, float64) {
		t.Helper()
		capture.charge.Store("")
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("anthropic-version", "2023-06-01")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body)
		}
		amount, err := strconv.ParseFloat(capture.charge.Load().(string), 64)
		if err != nil || amount == 0 {
			t.Fatalf("%s: cost %q", path, capture.charge.Load())
		}
		return w.Body.String(), amount
	}
	for _, model := range []string{"gpt-5.6-sol", "gpt-6-sol", "gpt-6.2-sol"} {
		plain := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}]}`, model)
		_, want := send(t, "/v1/chat/completions", plain) // without tools it stays on chat completions
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", model, stream), func(t *testing.T) {
				answer, got := send(t, "/v1/chat/completions", chatToolBody(model, stream, ""))
				if got != want {
					t.Errorf("chat completions with a tool: %v, want %v as without one", got, want)
				}
				if !strings.Contains(answer, `"cache_write_tokens":7000`) || !strings.Contains(answer, `"cached_tokens":4000`) {
					t.Errorf("the answer does not name the cache tokens: %s", answer)
				}
				tool := `"tools":[{"name":"get_weather","input_schema":{"type":"object"}}],"messages":[{"role":"user","content":"hi"}]`
				answer, got = send(t, "/v1/messages", fmt.Sprintf(`{"model":%q,"max_tokens":1000,"stream":%t,%s}`, model, stream, tool))
				if got != want {
					t.Errorf("messages with a tool: %v, want %v", got, want)
				}
				if !stream {
					var msg struct {
						Usage struct {
							Input  int `json:"input_tokens"`
							Read   int `json:"cache_read_input_tokens"`
							Create int `json:"cache_creation_input_tokens"`
						} `json:"usage"`
					}
					if err := json.Unmarshal([]byte(answer), &msg); err != nil || msg.Usage.Input != 1000 || msg.Usage.Read != 4000 || msg.Usage.Create != 7000 {
						t.Errorf("usage = %+v (%v), want 1000 in, 4000 read, 7000 written", msg.Usage, err)
					}
				}
			})
		}
	}
}
