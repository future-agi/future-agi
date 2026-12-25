package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

const (
	messagesAnswer = `{"id":"m","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`
	cohereAnswer   = `{"id":"c","finish_reason":"COMPLETE","message":{"role":"assistant","content":[{"type":"text","text":"ok"}]},"usage":{"tokens":{"input_tokens":1,"output_tokens":1}}}`
	geminiAnswer   = `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`
	converseAnswer = `{"output":{"message":{"role":"assistant","content":[{"text":"ok"}]}},"stopReason":"end_turn","usage":{"inputTokens":1,"outputTokens":1,"totalTokens":2}}`
)

// A setting that the provider's API has no place for is left out of the
// request, and the answer names it: the first one, and the one from the cache.
func TestChatNamesTheSettingsThatAProviderIsNotSent(t *testing.T) {
	const all = `"seed":7,"logprobs":true,"top_logprobs":2,"frequency_penalty":0.5,"presence_penalty":0.5,"logit_bias":{"5":3},
		"reasoning_effort":"high","verbosity":"low","service_tier":"flex","prediction":{"type":"content","content":"x"},
		"top_k":4,"min_p":0.1,"repetition_penalty":1.1,"reasoning":{"max_tokens":9}`
	const ofOpenModels = ",top_k_unsupported,min_p_unsupported,repetition_penalty_unsupported,reasoning_unsupported"
	const sampling = "logprobs_unsupported,top_logprobs_unsupported,frequency_penalty_unsupported,presence_penalty_unsupported,logit_bias_unsupported,prediction_unsupported"
	const common = "seed_unsupported," + sampling
	for _, tc := range []struct {
		name, answer, model, settings, want string
		open                                func(config.ProviderConfig) (providers.Provider, error)
	}{
		{"anthropic", messagesAnswer, "claude-omitted", all + `,"response_format":{"type":"json_object"}`,
			common + ",response_format_unsupported,reasoning_effort_unsupported,verbosity_unsupported" + ofOpenModels + ",service_tier_unsupported",
			func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }},
		{"minimax", messagesAnswer, "minimax-omitted", all, common + ",verbosity_unsupported" + ofOpenModels + ",service_tier_unsupported",
			func(c config.ProviderConfig) (providers.Provider, error) {
				c.Type = "minimax"
				return anthropic.New("minimax", c)
			}},
		{"cohere", cohereAnswer, "command-omitted",
			all + `,"response_format":{"type":"json_schema","json_schema":{"name":"a","schema":{"type":"object"}}}`,
			sampling + ",json_schema_unsupported,reasoning_effort_unsupported,verbosity_unsupported" + ofOpenModels + ",service_tier_unsupported",
			func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }},
		{"gemini", geminiAnswer, "gemini-omitted", all, sampling + ",verbosity_unsupported" + ofOpenModels + ",service_tier_unsupported",
			func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }},
		{"bedrock", converseAnswer, "amazon.nova-omitted-v1:0", all,
			common + ",reasoning_effort_unsupported,verbosity_unsupported" + ofOpenModels + ",service_tier_unsupported",
			func(c config.ProviderConfig) (providers.Provider, error) {
				c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
				return bedrock.New("bedrock", c)
			}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				first := calls.Add(1) == 1
				body, _ := io.ReadAll(r.Body)
				if sent, named := strings.Contains(string(body), `"seed":7`), strings.Contains(tc.want, "seed_unsupported"); first && sent == named {
					t.Errorf("seed sent: %v, named as left out: %v: %s", sent, named, body)
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(tc.answer))
			}))
			t.Cleanup(upstream.Close)
			p, err := tc.open(config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider(tc.name, p, []string{tc.model})
			ask := func(settings string) *httptest.ResponseRecorder {
				return postCachedBridge(t, srv, "/v1/chat/completions", `{"model":"`+tc.model+`","messages":[{"role":"user","content":"hello"}]`+settings+`}`)
			}
			for _, status := range []string{"miss", "hit_exact"} {
				w := ask("," + tc.settings)
				if w.Code != http.StatusOK || w.Header().Get("x-agentcc-cache") != status {
					t.Fatalf("status %d, cache %q, want 200 and %q: %s", w.Code, w.Header().Get("x-agentcc-cache"), status, w.Body)
				}
				if got := w.Header().Get("x-agentcc-translation-drops"); got != tc.want {
					t.Errorf("%s: named\n%s, want\n%s", status, got, tc.want)
				}
			}
			// Values that ask for nothing are not a loss.
			w := ask(`,"logprobs":false,"top_logprobs":0,"frequency_penalty":0,"presence_penalty":0,"logit_bias":{},"n":1,"service_tier":"auto","reasoning_effort":null,"top_k":0,"min_p":0,"repetition_penalty":1,"reasoning":null`)
			if got := w.Header().Get("x-agentcc-translation-drops"); w.Code != http.StatusOK || got != "" {
				t.Errorf("status %d, named %q, want nothing", w.Code, got)
			}
			if got := calls.Load(); got != 2 {
				t.Errorf("upstream calls = %d, want 2", got)
			}
		})
	}
}

// A streamed answer names them too, in the headers that go out before it.
func TestStreamedChatNamesTheSettingsThatAProviderIsNotSent(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for _, event := range []string{
			`{"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"m","content":[],"usage":{"input_tokens":1,"output_tokens":0}}}`,
			`{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`,
			`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}`,
			`{"type":"content_block_stop","index":0}`,
			`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}`,
			`{"type":"message_stop"}`,
		} {
			_, _ = io.WriteString(w, "data: "+event+"\n\n")
		}
	}))
	t.Cleanup(upstream.Close)
	p, err := anthropic.New("anthropic", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.registry.RegisterProvider("anthropic", p, []string{"claude-omitted"})
	w := postCachedBridge(t, srv, "/v1/chat/completions",
		`{"model":"claude-omitted","stream":true,"messages":[{"role":"user","content":"hello"}],"seed":7,"reasoning_effort":"high"}`)
	if got := w.Header().Get("x-agentcc-translation-drops"); w.Code != http.StatusOK || got != "seed_unsupported,reasoning_effort_unsupported" {
		t.Errorf("status %d, named %q: %s", w.Code, got, w.Body)
	}
	if !strings.Contains(w.Body.String(), `"content":"ok"`) {
		t.Errorf("the stream did not reach the caller: %s", w.Body)
	}
}
