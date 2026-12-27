package server

import (
	"context"
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type callerMetaCapture struct {
	mu   sync.Mutex
	seen map[string]json.RawMessage
}

func (p *callerMetaCapture) Name() string      { return "caller-meta-capture" }
func (p *callerMetaCapture) Priority() int     { return 900 }
func (p *callerMetaCapture) PostPriority() int { return 900 }
func (p *callerMetaCapture) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *callerMetaCapture) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.seen = maps.Clone(rc.CallerMetadata)
	return pipeline.ResultContinue()
}
func (p *callerMetaCapture) last() map[string]json.RawMessage {
	p.mu.Lock()
	defer p.mu.Unlock()
	return maps.Clone(p.seen)
}

func TestBodyMetadataRecordedOnCompletionsEmbeddingsAndMessages(t *testing.T) {
	var upstreamMu sync.Mutex
	var lastUpstreamBody string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if r.Method == http.MethodPost { // not the gateway's check at the start, a GET
			upstreamMu.Lock()
			lastUpstreamBody = string(raw)
			upstreamMu.Unlock()
		}
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasSuffix(r.URL.Path, "/embeddings"):
			_, _ = io.WriteString(w, `{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"model":"text-embedding-3-small","usage":{"prompt_tokens":2,"total_tokens":2}}`)
		case strings.HasSuffix(r.URL.Path, "/messages"):
			_, _ = io.WriteString(w, `{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-4-20250514","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":2,"output_tokens":1}}`)
		default:
			_, _ = io.WriteString(w, `{"id":"cmpl_1","object":"text_completion","created":1,"model":"gpt-3.5-turbo-instruct","choices":[{"text":"ok","index":0,"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}`)
		}
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "test-openai",
		APIFormat: "openai",
		Models:    []string{"gpt-3.5-turbo-instruct", "text-embedding-3-small"},
	}
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "test-anthropic",
		APIFormat: "anthropic",
		Models:    []string{"claude-sonnet-4-20250514"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	capture := &callerMetaCapture{}
	srv := New(cfg, "", registry, pipeline.NewEngine(capture), nil, nil, nil, nil, nil, nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	for _, tc := range []struct {
		name            string
		path            string
		body            string
		wantExactPassth bool
	}{
		{
			name: "completions",
			path: "/v1/completions",
			body: `{"model":"gpt-3.5-turbo-instruct","prompt":"hi","metadata":{"application":"app-c","env":"body"}}`,
		},
		{
			name: "embeddings",
			path: "/v1/embeddings",
			body: `{"model":"text-embedding-3-small","input":"hi","metadata":{"application":"app-e","env":"body"}}`,
		},
		{
			name:            "messages",
			path:            "/v1/messages",
			body:            `{"model":"claude-sonnet-4-20250514","max_tokens":16,"messages":[{"role":"user","content":"hi"}],"metadata":{"application":"app-m","env":"body","user_id":"u1"}}`,
			wantExactPassth: true,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// Body metadata alone is captured, and upstream body is preserved.
			req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("%s = %d %.200s, want 200", tc.path, w.Code, w.Body)
			}
			got := capture.last()
			if string(got["env"]) != `"body"` || len(got["application"]) == 0 {
				t.Fatalf("%s body metadata = %v, want application and env=\"body\"", tc.path, got)
			}
			if tc.wantExactPassth {
				if string(got["user_id"]) != `"u1"` {
					t.Errorf("messages metadata = %v, want user_id=\"u1\"", got)
				}
				upstreamMu.Lock()
				sent := lastUpstreamBody
				upstreamMu.Unlock()
				if sent != tc.body {
					t.Errorf("messages upstream body changed: got %s, want %s", sent, tc.body)
				}
			}

			// Header and body together merge with header winning on conflict.
			req2 := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
			req2.Header.Set("Content-Type", "application/json")
			req2.Header.Set("x-agentcc-metadata", `{"env":"header","team":"core"}`)
			w2 := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w2, req2)
			if w2.Code != http.StatusOK {
				t.Fatalf("%s with header = %d %.200s, want 200", tc.path, w2.Code, w2.Body)
			}
			got2 := capture.last()
			if string(got2["env"]) != `"header"` || string(got2["team"]) != `"core"` || string(got2["application"]) != string(got["application"]) {
				t.Fatalf("%s merged metadata = %v, want header env/team + body application", tc.path, got2)
			}
		})
	}
}
