package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	validationplugin "github.com/futureagi/agentcc-gateway/internal/plugins/validation"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type capturedUpstreamReq struct {
	Path   string
	Model  string
	Stream bool
	Body   map[string]any
}

type gemini3TestUpstream struct {
	mu      sync.Mutex
	reqs    []capturedUpstreamReq
	failFor func(model string, callIndex int) bool
	srv     *httptest.Server
}

func newGemini3TestUpstream(t *testing.T, failFor func(model string, callIndex int) bool) *gemini3TestUpstream {
	t.Helper()
	u := &gemini3TestUpstream{failFor: failFor}
	u.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"models":[]}`))
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		_ = json.Unmarshal(raw, &body)

		stream := strings.Contains(r.URL.Path, ":streamGenerateContent")
		model := extractGeminiPathModel(r.URL.Path)

		u.mu.Lock()
		idx := len(u.reqs)
		u.reqs = append(u.reqs, capturedUpstreamReq{
			Path:   r.URL.Path,
			Model:  model,
			Stream: stream,
			Body:   body,
		})
		u.mu.Unlock()

		if u.failFor != nil && u.failFor(model, idx) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":{"code":503,"message":"unavailable","status":"UNAVAILABLE"}}`))
			return
		}
		if stream {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte(
				"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]},\"finishReason\":\"STOP\"}]," +
					"\"usageMetadata\":{\"promptTokenCount\":10,\"candidatesTokenCount\":5,\"totalTokenCount\":15}}\n\n",
			))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"totalTokenCount":15}}`))
	}))
	t.Cleanup(u.srv.Close)
	return u
}

func (u *gemini3TestUpstream) snapshot() []capturedUpstreamReq {
	u.mu.Lock()
	defer u.mu.Unlock()
	out := make([]capturedUpstreamReq, len(u.reqs))
	copy(out, u.reqs)
	return out
}

func extractGeminiPathModel(path string) string {
	trimmed := strings.TrimPrefix(path, "/v1beta/models/")
	if idx := strings.Index(trimmed, ":"); idx >= 0 {
		return trimmed[:idx]
	}
	return trimmed
}

type openaiTestUpstream struct {
	mu      sync.Mutex
	reqs    []capturedUpstreamReq
	failFor func(model string, callIndex int) bool
	srv     *httptest.Server
}

func newOpenAITestUpstream(t *testing.T, failFor func(model string, callIndex int) bool) *openaiTestUpstream {
	t.Helper()
	u := &openaiTestUpstream{failFor: failFor}
	u.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		_ = json.Unmarshal(raw, &body)
		model, _ := body["model"].(string)
		stream, _ := body["stream"].(bool)

		u.mu.Lock()
		idx := len(u.reqs)
		u.reqs = append(u.reqs, capturedUpstreamReq{
			Path:   r.URL.Path,
			Model:  model,
			Stream: stream,
			Body:   body,
		})
		u.mu.Unlock()

		if u.failFor != nil && u.failFor(model, idx) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":{"message":"unavailable","type":"server_error"}}`))
			return
		}
		if stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15}}\n\n", model)
			_, _ = w.Write([]byte("data: [DONE]\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"chatcmpl-1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`, model)
	}))
	t.Cleanup(u.srv.Close)
	return u
}

func (u *openaiTestUpstream) snapshot() []capturedUpstreamReq {
	u.mu.Lock()
	defer u.mu.Unlock()
	out := make([]capturedUpstreamReq, len(u.reqs))
	copy(out, u.reqs)
	return out
}

func geminiThinkingDetails(body map[string]any) (level string, hasLevel bool, includeThoughts bool, hasInclude bool, hasConfig bool) {
	gc, ok := body["generationConfig"].(map[string]any)
	if !ok {
		return "", false, false, false, false
	}
	tc, ok := gc["thinkingConfig"].(map[string]any)
	if !ok {
		return "", false, false, false, false
	}
	hasConfig = true
	if lvl, ok := tc["thinkingLevel"].(string); ok {
		level = lvl
		hasLevel = true
	}
	if inc, ok := tc["includeThoughts"].(bool); ok {
		includeThoughts = inc
		hasInclude = true
	}
	return level, hasLevel, includeThoughts, hasInclude, hasConfig
}

func newGemini3GatewayServer(t *testing.T, configure func(cfg *config.Config)) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	configure(cfg)
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

func g3PostMessages(srv *Server, body string, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	return rec
}

func g3PostChat(srv *Server, body string, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	return rec
}

func TestAnthropicMessages_Gemini3EffortMatrix(t *testing.T) {
	allModels := []string{
		"gemini-3.8-flash",
		"vertex_ai/gemini-3.7-flash",
		"perplexity/google/gemini-3.8-flash",
		"gemini-3-pro-image",
		"gemini-3-flash-tts",
		"gemini-3-flash-transcribe",
		"gemini-3.8-live",
		"gemini-2.5-flash",
		"gemini-4-hydrogen",
	}

	cases := []struct {
		name               string
		model              string
		extra              string
		wantLevel          string
		wantIncludeSummary bool
		wantThinkingDrop   bool
	}{
		{
			name:               "gemini-3.8-flash effort low sends low without summaries",
			model:              "gemini-3.8-flash",
			extra:              `,"output_config":{"effort":"low"}`,
			wantLevel:          "low",
			wantIncludeSummary: false,
		},
		{
			name:               "vertex_ai/gemini-3.7-flash effort low sends low without summaries",
			model:              "vertex_ai/gemini-3.7-flash",
			extra:              `,"output_config":{"effort":"low"}`,
			wantLevel:          "low",
			wantIncludeSummary: false,
		},
		{
			name:               "multi-segment perplexity/google/gemini-3.8-flash effort low sends low without summaries",
			model:              "perplexity/google/gemini-3.8-flash",
			extra:              `,"output_config":{"effort":"low"}`,
			wantLevel:          "low",
			wantIncludeSummary: false,
		},
		{
			name:             "gemini-3.8-flash effort high sends no level",
			model:            "gemini-3.8-flash",
			extra:            `,"output_config":{"effort":"high"}`,
			wantLevel:        "",
			wantThinkingDrop: false,
		},
		{
			name:             "vertex_ai/gemini-3.7-flash effort high sends no level",
			model:            "vertex_ai/gemini-3.7-flash",
			extra:            `,"output_config":{"effort":"high"}`,
			wantLevel:        "",
			wantThinkingDrop: false,
		},
		{
			name:             "gemini-3.8-flash thinking disabled sends no level",
			model:            "gemini-3.8-flash",
			extra:            `,"thinking":{"type":"disabled"}`,
			wantLevel:        "",
			wantThinkingDrop: true,
		},
		{
			name:             "vertex_ai/gemini-3.7-flash thinking disabled sends no level",
			model:            "vertex_ai/gemini-3.7-flash",
			extra:            `,"thinking":{"type":"disabled"}`,
			wantLevel:        "",
			wantThinkingDrop: true,
		},
		{
			name:             "gemini-3.8-flash thinking budget sends no level",
			model:            "gemini-3.8-flash",
			extra:            `,"thinking":{"type":"enabled","budget_tokens":4096}`,
			wantLevel:        "",
			wantThinkingDrop: true,
		},
		{
			name:             "vertex_ai/gemini-3.7-flash thinking budget sends no level",
			model:            "vertex_ai/gemini-3.7-flash",
			extra:            `,"thinking":{"type":"enabled","budget_tokens":4096}`,
			wantLevel:        "",
			wantThinkingDrop: true,
		},
		{
			name:               "gemini-3.8-flash with thinking and effort low sends low without summaries and keeps drop",
			model:              "gemini-3.8-flash",
			extra:              `,"thinking":{"type":"disabled"},"output_config":{"effort":"low"}`,
			wantLevel:          "low",
			wantIncludeSummary: false,
			wantThinkingDrop:   true,
		},
		{
			name:      "gemini-3 image name effort low sends no level",
			model:     "gemini-3-pro-image",
			extra:     `,"output_config":{"effort":"low"}`,
			wantLevel: "",
		},
		{
			name:      "gemini-3 tts name effort low sends no level",
			model:     "gemini-3-flash-tts",
			extra:     `,"output_config":{"effort":"low"}`,
			wantLevel: "",
		},
		{
			name:      "gemini-3 transcribe name effort low sends no level",
			model:     "gemini-3-flash-transcribe",
			extra:     `,"output_config":{"effort":"low"}`,
			wantLevel: "",
		},
		{
			name:      "gemini-3 live name effort low sends no level",
			model:     "gemini-3.8-live",
			extra:     `,"output_config":{"effort":"low"}`,
			wantLevel: "",
		},
		{
			name:      "gemini-2.5 effort low sends no level",
			model:     "gemini-2.5-flash",
			extra:     `,"output_config":{"effort":"low"}`,
			wantLevel: "",
		},
		{
			name:               "gemini-4 effort low unchanged with summaries included",
			model:              "gemini-4-hydrogen",
			extra:              `,"output_config":{"effort":"low"}`,
			wantLevel:          "low",
			wantIncludeSummary: true,
		},
	}

	for _, stream := range []bool{false, true} {
		for _, tc := range cases {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.name, stream), func(t *testing.T) {
				up := newGemini3TestUpstream(t, nil)
				off := false
				srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       allModels,
						AutoDiscover: &off,
					}
				})

				body := fmt.Sprintf(`{"model":%q,"max_tokens":64,"stream":%v,"messages":[{"role":"user","content":"hi"}]%s}`, tc.model, stream, tc.extra)
				rec := g3PostMessages(srv, body, nil)
				if rec.Code != http.StatusOK {
					t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
				}
				reqs := up.snapshot()
				if len(reqs) != 1 {
					t.Fatalf("upstream calls=%d, want 1", len(reqs))
				}
				gotLvl, hasLvl, gotInc, hasInc, hasCfg := geminiThinkingDetails(reqs[0].Body)
				if tc.wantLevel == "" {
					if hasCfg || hasLvl {
						t.Fatalf("expected no thinkingConfig, got level=%q includeThoughts=%v body=%v", gotLvl, gotInc, reqs[0].Body)
					}
				} else {
					if !hasLvl || gotLvl != tc.wantLevel {
						t.Fatalf("thinkingLevel=(%q, %v), want (%q, true)", gotLvl, hasLvl, tc.wantLevel)
					}
					if tc.wantIncludeSummary {
						if !hasInc || !gotInc {
							t.Fatalf("expected includeThoughts=true, got (%v, present=%v)", gotInc, hasInc)
						}
					} else {
						if hasInc && gotInc {
							t.Fatalf("expected no thought summaries (includeThoughts omitted/false), got true")
						}
					}
				}
				dropsHeader := rec.Header().Get("x-agentcc-translation-drops")
				hasDrop := strings.Contains(dropsHeader, "thinking_unsupported")
				if hasDrop != tc.wantThinkingDrop {
					t.Fatalf("x-agentcc-translation-drops=%q (has thinking_unsupported=%v), want %v", dropsHeader, hasDrop, tc.wantThinkingDrop)
				}
				wantEffortDrop := strings.Contains(tc.extra, `"effort"`) && tc.wantLevel == ""
				if got := strings.Contains(dropsHeader, "effort_unsupported"); got != wantEffortDrop {
					t.Fatalf("x-agentcc-translation-drops=%q (has effort_unsupported=%v), want %v", dropsHeader, got, wantEffortDrop)
				}
			})
		}
	}
}

func TestAnthropicMessages_Gemini3ModelFallbacks(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("gemini3_low_to_gemini25/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-3.8-flash"
			})
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash", "gemini-2.5-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-3.8-flash": {"gemini-2.5-flash"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("calls=%d, want 2", len(reqs))
			}
			lvl0, has0, inc0, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !has0 || lvl0 != "low" || inc0 {
				t.Fatalf("hop 0 (gemini-3.8-flash): level=(%q,%v) includeThoughts=%v, want low without summaries", lvl0, has0, inc0)
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(reqs[1].Body); hasCfg1 || has1 {
				t.Fatalf("hop 1 (gemini-2.5-flash): expected no thinkingConfig, got %v", reqs[1].Body)
			}
		})

		t.Run(fmt.Sprintf("gemini3_low_to_openai/stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			oaiUp := newOpenAITestUpstream(t, nil)
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-3.8-flash": {"gpt-4o"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			gemReqs := gemUp.snapshot()
			if len(gemReqs) != 1 {
				t.Fatalf("gemini calls=%d, want 1", len(gemReqs))
			}
			lvl0, has0, inc0, _, _ := geminiThinkingDetails(gemReqs[0].Body)
			if !has0 || lvl0 != "low" || inc0 {
				t.Fatalf("hop 0 (gemini-3.8-flash): level=(%q,%v) inc=%v, want low without summaries", lvl0, has0, inc0)
			}
			oaiReqs := oaiUp.snapshot()
			if len(oaiReqs) != 1 {
				t.Fatalf("openai calls=%d, want 1", len(oaiReqs))
			}
			if eff, ok := oaiReqs[0].Body["reasoning_effort"]; ok {
				t.Fatalf("openai fallback should receive no reasoning_effort, got %v", eff)
			}
		})

		t.Run(fmt.Sprintf("gemini4_disabled_to_gemini3/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-4-hydrogen"
			})
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-4-hydrogen", "gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-4-hydrogen": {"gemini-3.8-flash"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"stream":%v,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("calls=%d, want 2", len(reqs))
			}
			lvl0, has0, inc0, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !has0 || lvl0 != "low" || !inc0 {
				t.Fatalf("hop 0 (gemini-4): level=(%q,%v) includeThoughts=%v, want low with summaries", lvl0, has0, inc0)
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(reqs[1].Body); hasCfg1 || has1 {
				t.Fatalf("hop 1 (gemini-3): must not receive minimal/level from gemini-4, got %v", reqs[1].Body)
			}
			if drops := rec.Header().Get("x-agentcc-translation-drops"); !strings.Contains(drops, "thinking_unsupported") {
				t.Fatalf("expected thinking_unsupported on gemini-4 -> gemini-3 reply, got %q", drops)
			}
		})

		t.Run(fmt.Sprintf("gemini4_high_to_gemini3/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-4-hydrogen"
			})
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-4-hydrogen", "gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-4-hydrogen": {"gemini-3.8-flash"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"stream":%v,"output_config":{"effort":"high"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("calls=%d, want 2", len(reqs))
			}
			lvl0, has0, _, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !has0 || lvl0 != "high" {
				t.Fatalf("hop 0 (gemini-4): level=(%q,%v), want high", lvl0, has0)
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(reqs[1].Body); hasCfg1 || has1 {
				t.Fatalf("hop 1 (gemini-3): expected no level, got %v", reqs[1].Body)
			}
		})

		t.Run(fmt.Sprintf("gemini4_disabled_to_gemini3_to_gemini4_clears_drop/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-4-hydrogen" || model == "gemini-3.8-flash"
			})
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-4-hydrogen", "gemini-3.8-flash", "gemini-4-argon"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-4-hydrogen": {"gemini-3.8-flash", "gemini-4-argon"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"top_k":40,"stream":%v,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 3 {
				t.Fatalf("calls=%d, want 3", len(reqs))
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(reqs[1].Body); hasCfg1 || has1 {
				t.Fatalf("hop 1 (gemini-3): expected no level, got %v", reqs[1].Body)
			}
			lvl2, has2, inc2, _, _ := geminiThinkingDetails(reqs[2].Body)
			if !has2 || lvl2 != "low" || !inc2 {
				t.Fatalf("hop 2 (gemini-4-argon): level=(%q,%v) inc=%v, want low with summaries", lvl2, has2, inc2)
			}
			drops := rec.Header().Get("x-agentcc-translation-drops")
			if strings.Contains(drops, "thinking_unsupported") {
				t.Fatalf("expected thinking_unsupported cleared on gemini-4-argon reply, got %q", drops)
			}
			if !strings.Contains(drops, "top_k_unsupported") {
				t.Fatalf("expected top_k_unsupported preserved on gemini-4-argon reply, got %q", drops)
			}
		})

		t.Run(fmt.Sprintf("gemini4_adaptive_to_gemini3_to_gemini4_clears_drop/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-4-hydrogen" || model == "gemini-3.8-flash"
			})
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-4-hydrogen", "gemini-3.8-flash", "gemini-4-argon"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-4-hydrogen": {"gemini-3.8-flash", "gemini-4-argon"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"stream":%v,"thinking":{"type":"adaptive"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			if drops := rec.Header().Get("x-agentcc-translation-drops"); strings.Contains(drops, "thinking_unsupported") {
				t.Fatalf("expected thinking_unsupported cleared on gemini-4-argon reply after adaptive thinking, got %q", drops)
			}
		})

		t.Run(fmt.Sprintf("gemini3_low_to_gemini25_to_gemini3_restores_low/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-3.8-flash" || model == "gemini-2.5-flash"
			})
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash", "gemini-2.5-flash", "vertex_ai/gemini-3.7-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-3.8-flash": {"gemini-2.5-flash", "vertex_ai/gemini-3.7-flash"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 3 {
				t.Fatalf("calls=%d, want 3", len(reqs))
			}
			lvl0, has0, inc0, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !has0 || lvl0 != "low" || inc0 {
				t.Fatalf("hop 0: level=(%q,%v) inc=%v, want low without summaries", lvl0, has0, inc0)
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(reqs[1].Body); hasCfg1 || has1 {
				t.Fatalf("hop 1 (gemini-2.5): expected no level, got %v", reqs[1].Body)
			}
			lvl2, has2, inc2, _, _ := geminiThinkingDetails(reqs[2].Body)
			if !has2 || lvl2 != "low" || inc2 {
				t.Fatalf("hop 2 (gemini-3.7): level=(%q,%v) inc=%v, want low without summaries", lvl2, has2, inc2)
			}
		})

		t.Run(fmt.Sprintf("non_gemini3_low_to_gemini3_gets_low/stream=%v", stream), func(t *testing.T) {
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			gemUp := newGemini3TestUpstream(t, nil)
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gpt-4o": {"gemini-3.8-flash"},
				}
			})
			body := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			oaiReqs := oaiUp.snapshot()
			if len(oaiReqs) != 1 {
				t.Fatalf("openai calls=%d, want 1", len(oaiReqs))
			}
			if eff, ok := oaiReqs[0].Body["reasoning_effort"]; ok {
				t.Fatalf("hop 0 (gpt-4o): expected no reasoning_effort, got %v", eff)
			}
			gemReqs := gemUp.snapshot()
			if len(gemReqs) != 1 {
				t.Fatalf("gemini calls=%d, want 1", len(gemReqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(gemReqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("hop 1 (gemini-3.8-flash): level=(%q,%v) inc=%v, want low without summaries", lvl, hasLvl, inc)
			}
		})

		t.Run(fmt.Sprintf("gemini4_high_to_openai_unchanged/stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			oaiUp := newOpenAITestUpstream(t, nil)
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-4-hydrogen"},
					AutoDiscover: &off,
				}
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-4-hydrogen": {"gpt-4o"},
				}
			})
			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"stream":%v,"output_config":{"effort":"high"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			oaiReqs := oaiUp.snapshot()
			if len(oaiReqs) != 1 {
				t.Fatalf("openai calls=%d, want 1", len(oaiReqs))
			}
			if eff, _ := oaiReqs[0].Body["reasoning_effort"].(string); eff != "high" {
				t.Fatalf("gemini-4 effort=high -> gpt-4o: reasoning_effort=%q, want high", eff)
			}
		})
	}
}

func TestAnthropicMessages_Gemini3ProviderFailoverModelOverride(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("failover_gemini3_low_to_gemini25/stream=%v", stream), func(t *testing.T) {
			primaryUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			backupUp := newGemini3TestUpstream(t, nil)
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex-primary"] = config.ProviderConfig{
					BaseURL:      primaryUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Providers["vertex-backup"] = config.ProviderConfig{
					BaseURL:      backupUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-2.5-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"gemini-3.8-flash": {
						{Provider: "vertex-primary", Priority: 1},
						{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-2.5-flash"},
					},
				}
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			pReqs := primaryUp.snapshot()
			bReqs := backupUp.snapshot()
			if len(pReqs) != 1 || len(bReqs) != 1 {
				t.Fatalf("primary=%d backup=%d, want 1 each", len(pReqs), len(bReqs))
			}
			lvl0, has0, inc0, _, _ := geminiThinkingDetails(pReqs[0].Body)
			if !has0 || lvl0 != "low" || inc0 {
				t.Fatalf("primary hop: level=(%q,%v) inc=%v, want low without summaries", lvl0, has0, inc0)
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(bReqs[0].Body); hasCfg1 || has1 {
				t.Fatalf("backup failover hop (gemini-2.5-flash): expected no level, got %v", bReqs[0].Body)
			}
		})

		t.Run(fmt.Sprintf("failover_gemini4_disabled_to_gemini3/stream=%v", stream), func(t *testing.T) {
			primaryUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			backupUp := newGemini3TestUpstream(t, nil)
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex-primary"] = config.ProviderConfig{
					BaseURL:      primaryUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-4-hydrogen"},
					AutoDiscover: &off,
				}
				cfg.Providers["vertex-backup"] = config.ProviderConfig{
					BaseURL:      backupUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"gemini-4-hydrogen": {
						{Provider: "vertex-primary", Priority: 1},
						{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-3.8-flash"},
					},
				}
			})

			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"stream":%v,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			bReqs := backupUp.snapshot()
			if len(bReqs) != 1 {
				t.Fatalf("backup calls=%d, want 1", len(bReqs))
			}
			if _, has1, _, _, hasCfg1 := geminiThinkingDetails(bReqs[0].Body); hasCfg1 || has1 {
				t.Fatalf("backup failover hop (gemini-3.8-flash): expected no level, got %v", bReqs[0].Body)
			}
			if drops := rec.Header().Get("x-agentcc-translation-drops"); !strings.Contains(drops, "thinking_unsupported") {
				t.Fatalf("expected thinking_unsupported after failover to gemini-3, got %q", drops)
			}
		})
	}
}

func TestAnthropicMessages_Gemini3FullRouteAndAutoRouting(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("vertex_gemini38_full_route_preserves_messages_mark/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			srv := newGemini3GatewayServer(t, func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"vertex_ai/gemini-3.8-flash", "gemini-3.8-flash"},
					AutoDiscover: &off,
				}
			})

			msgBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recMsg := g3PostMessages(srv, msgBody, nil)
			if recMsg.Code != http.StatusOK {
				t.Fatalf("messages status=%d body=%s", recMsg.Code, recMsg.Body.String())
			}

			chatBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"reasoning_effort":"low","messages":[{"role":"user","content":"hi"}]}`, stream)
			recChat := g3PostChat(srv, chatBody, nil)
			if recChat.Code != http.StatusOK {
				t.Fatalf("chat status=%d body=%s", recChat.Code, recChat.Body.String())
			}

			reqs := up.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("upstream calls=%d, want 2", len(reqs))
			}
			if reqs[0].Model != "gemini-3.8-flash" {
				t.Fatalf("upstream model=%q, want gemini-3.8-flash", reqs[0].Model)
			}
			// Messages route sets TranslatedFrom="anthropic", which suppresses includeThoughts at the adapter.
			lvl0, has0, inc0, hasInc0, _ := geminiThinkingDetails(reqs[0].Body)
			if !has0 || lvl0 != "low" || (hasInc0 && inc0) {
				t.Fatalf("messages call: level=(%q,%v) includeThoughts=(%v,%v), want low without summaries", lvl0, has0, inc0, hasInc0)
			}
			// Native chat route has empty TranslatedFrom and keeps includeThoughts=true.
			lvl1, has1, inc1, hasInc1, _ := geminiThinkingDetails(reqs[1].Body)
			if !has1 || lvl1 != "low" || !hasInc1 || !inc1 {
				t.Fatalf("chat call: level=(%q,%v) includeThoughts=(%v,%v), want low with summaries", lvl1, has1, inc1, hasInc1)
			}
		})
	}

	t.Run("auto_routing_accepts_vertex_gemini38_with_reasoning_effort_low", func(t *testing.T) {
		const orgID = "org-g3-auto"
		const apiKey = "test-org-key-g3-auto"
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
				up := newGemini3TestUpstream(t, nil)
				off := false
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{{
					Name:     "auto-key",
					Key:      apiKey,
					Owner:    orgID,
					KeyType:  "byok",
					Metadata: map[string]string{"org_id": orgID},
				}}
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      up.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"vertex_ai/gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatalf("creating registry: %v", err)
				}
				keyStore := auth.NewKeyStore(cfg.Auth)
				db := testModelDBPtr()
				tenants := tenant.NewStore()
				tenants.Set(orgID, &tenant.OrgConfig{
					Providers: map[string]*tenant.ProviderConfig{
						"vertex": {
							APIKey:    "org-test-key",
							APIFormat: "gemini",
							Models:    []string{"vertex_ai/gemini-3.8-flash"},
							Enabled:   true,
						},
					},
					Routing: &tenant.RoutingConfig{
						Auto: &tenant.AutoRoutingConfig{
							Preference: "cost",
							Candidates: []string{"vertex_ai/gemini-3.8-flash"},
						},
					},
				})
				vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
				vp.SetTenantStore(tenants)
				engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp)
				srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
				releaseTestServer(t, srv)
				srv.ready.Store(true)

				body := fmt.Sprintf(`{"model":"auto","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"inspect codebase"}]}`, stream)
				rec := g3PostMessages(srv, body, map[string]string{"Authorization": "Bearer " + apiKey})
				if rec.Code != http.StatusOK {
					t.Fatalf("auto /v1/messages status=%d body=%s, want 200", rec.Code, rec.Body.String())
				}
				reqs := up.snapshot()
				if len(reqs) != 1 {
					t.Fatalf("upstream calls=%d, want 1", len(reqs))
				}
				lvl, hasLvl, inc, hasInc, _ := geminiThinkingDetails(reqs[0].Body)
				if !hasLvl || lvl != "low" || (hasInc && inc) {
					t.Fatalf("auto /v1/messages: level=(%q,%v) includeThoughts=(%v,%v), want low without summaries", lvl, hasLvl, inc, hasInc)
				}
			})
		}
	})
}

func TestAnthropicMessages_Gemini3OrgReasoningDisabled(t *testing.T) {
	const orgID = "org-g3-no-reasoning"
	const apiKey = "test-org-key-g3-reasoning"

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("direct/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "byok",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      up.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash", "vertex_ai/gemini-3.7-flash", "gemini-4-argon"},
				AutoDiscover: &off,
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"vertex": {
						APIKey:    "org-test-key",
						APIFormat: "gemini",
						Models:    []string{"vertex_ai/gemini-3.8-flash", "vertex_ai/gemini-3.7-flash", "gemini-4-argon"},
						Enabled:   true,
					},
				},
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"vertex_ai/gemini-3.8-flash": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
						"gemini-4-argon": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			recDrops := &metadataDropsRecorder{}
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp, recDrops)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}

			// Gemini 3 with org reasoning=false and effort=low (no thinking): 200, no level, no thinking_unsupported drop.
			lowBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLow := g3PostMessages(srv, lowBody, hdrs)
			if recLow.Code != http.StatusOK {
				t.Fatalf("direct effort=low with org reasoning=false: status=%d body=%s, want 200", recLow.Code, recLow.Body.String())
			}
			if gotHdr := recLow.Header().Get("x-agentcc-translation-drops"); strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("direct effort=low (no thinking) header=%q, want no thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops.last(); strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("direct effort=low (no thinking) metadata=%q, want no thinking_unsupported", gotMeta)
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("direct effort=low upstream calls=%d, want 1", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("direct effort=low with org reasoning=false should send no thinkingConfig, got %v", reqs[0].Body)
			}

			// Gemini 3 with org reasoning=false and effort=low + thinking: 200, no level, thinking_unsupported present in header & metadata.
			lowThinkingBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLowThinking := g3PostMessages(srv, lowThinkingBody, hdrs)
			if recLowThinking.Code != http.StatusOK {
				t.Fatalf("direct effort=low+thinking with org reasoning=false: status=%d body=%s, want 200", recLowThinking.Code, recLowThinking.Body.String())
			}
			if gotHdr := recLowThinking.Header().Get("x-agentcc-translation-drops"); !strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("direct effort=low+thinking header=%q, want thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops.last(); !strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("direct effort=low+thinking metadata=%q, want thinking_unsupported", gotMeta)
			}
			reqs = up.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("direct effort=low+thinking upstream calls=%d, want 2", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[1].Body); hasCfg || hasLvl {
				t.Fatalf("direct effort=low+thinking with org reasoning=false should send no thinkingConfig, got %v", reqs[1].Body)
			}

			// Gemini 3 with org reasoning=false and effort=high: 200, no level.
			highBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"high"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recHigh := g3PostMessages(srv, highBody, hdrs)
			if recHigh.Code != http.StatusOK {
				t.Fatalf("direct effort=high with org reasoning=false: status=%d body=%s, want 200", recHigh.Code, recHigh.Body.String())
			}
			reqs = up.snapshot()
			if len(reqs) != 3 {
				t.Fatalf("direct effort=high upstream calls=%d, want 3", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[2].Body); hasCfg || hasLvl {
				t.Fatalf("direct effort=high should send no level, got %v", reqs[2].Body)
			}

			// Control: another Gemini 3 model without reasoning=false still sends low without summaries.
			ctrlG3Body := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.7-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recCtrlG3 := g3PostMessages(srv, ctrlG3Body, hdrs)
			if recCtrlG3.Code != http.StatusOK {
				t.Fatalf("control gemini-3.7 effort=low: status=%d body=%s, want 200", recCtrlG3.Code, recCtrlG3.Body.String())
			}
			reqs = up.snapshot()
			if len(reqs) != 4 {
				t.Fatalf("control gemini-3.7 upstream calls=%d, want 4", len(reqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(reqs[3].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("control gemini-3.7 effort=low: level=(%q,%v) inc=%v, want low without summaries", lvl, hasLvl, inc)
			}

			// Control: Gemini 4 with org reasoning=false keeps dev's 400 refusal untouched.
			g4Body := fmt.Sprintf(`{"model":"gemini-4-argon","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recG4 := g3PostMessages(srv, g4Body, hdrs)
			if recG4.Code != http.StatusBadRequest {
				t.Fatalf("control gemini-4 effort=low with org reasoning=false: status=%d body=%s, want 400", recG4.Code, recG4.Body.String())
			}
			if !strings.Contains(recG4.Body.String(), "reasoning") {
				t.Fatalf("control gemini-4 400 body should name reasoning, got %s", recG4.Body.String())
			}
			if len(up.snapshot()) != 4 {
				t.Fatalf("refused gemini-4 must not reach upstream, got %d calls", len(up.snapshot()))
			}
		})

		t.Run(fmt.Sprintf("direct_renamed_model_reasoning_disabled/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "internal-org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      up.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash", "gemini-3.8-flash", "gemini-4-argon"},
				AutoDiscover: &off,
			}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"fast": {
					{Provider: "vertex", Priority: 1, ModelOverride: "vertex_ai/gemini-3.8-flash"},
				},
				"fast-g4": {
					{Provider: "vertex", Priority: 1, ModelOverride: "gemini-4-argon"},
				},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"fast": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
						"fast-g4": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			recDrops := &metadataDropsRecorder{}
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp, recDrops)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}

			lowBody := fmt.Sprintf(`{"model":"fast","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLow := g3PostMessages(srv, lowBody, hdrs)
			if recLow.Code != http.StatusOK {
				t.Fatalf("renamed model effort=low with org reasoning=false: status=%d body=%s, want 200", recLow.Code, recLow.Body.String())
			}
			if gotHdr := recLow.Header().Get("x-agentcc-translation-drops"); strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("renamed model effort=low (no thinking) header=%q, want no thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops.last(); strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("renamed model effort=low (no thinking) metadata=%q, want no thinking_unsupported", gotMeta)
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("renamed model effort=low upstream calls=%d, want 1", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("renamed model effort=low with org reasoning=false should send no thinkingConfig, got %v", reqs[0].Body)
			}

			lowThinkingBody := fmt.Sprintf(`{"model":"fast","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLowThinking := g3PostMessages(srv, lowThinkingBody, hdrs)
			if recLowThinking.Code != http.StatusOK {
				t.Fatalf("renamed model effort=low+thinking with org reasoning=false: status=%d body=%s, want 200", recLowThinking.Code, recLowThinking.Body.String())
			}
			if gotHdr := recLowThinking.Header().Get("x-agentcc-translation-drops"); !strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("renamed model effort=low+thinking header=%q, want thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops.last(); !strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("renamed model effort=low+thinking metadata=%q, want thinking_unsupported", gotMeta)
			}
			reqs = up.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("renamed model effort=low+thinking upstream calls=%d, want 2", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[1].Body); hasCfg || hasLvl {
				t.Fatalf("renamed model effort=low+thinking with org reasoning=false should send no thinkingConfig, got %v", reqs[1].Body)
			}

			// Control: renamed Gemini 4 model keeps dev's 400 refusal untouched.
			g4Body := fmt.Sprintf(`{"model":"fast-g4","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recG4 := g3PostMessages(srv, g4Body, hdrs)
			if recG4.Code != http.StatusBadRequest {
				t.Fatalf("control renamed gemini-4 effort=low with org reasoning=false: status=%d body=%s, want 400", recG4.Code, recG4.Body.String())
			}
			if len(up.snapshot()) != 2 {
				t.Fatalf("refused renamed gemini-4 must not reach upstream, got %d calls", len(up.snapshot()))
			}

			// Fallback from renamed disabled model ("fast" -> gemini-3.8-flash, 503) to enabled gemini-3.7-flash restores low.
			fbUp := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-3.8-flash"
			})
			cfgFB := config.DefaultConfig()
			cfgFB.Auth.Enabled = true
			cfgFB.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "internal-org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfgFB.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      fbUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash", "vertex_ai/gemini-3.7-flash"},
				AutoDiscover: &off,
			}
			cfgFB.Routing.DefaultStrategy = "round-robin"
			cfgFB.Routing.Failover = config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   2,
				OnStatusCodes: []int{503},
			}
			cfgFB.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"fast": {
					{Provider: "vertex", Priority: 1, ModelOverride: "vertex_ai/gemini-3.8-flash"},
				},
			}
			cfgFB.Routing.ModelFallbacks = map[string][]string{
				"fast": {"vertex_ai/gemini-3.7-flash"},
			}
			regFB, err := providers.NewRegistry(cfgFB)
			if err != nil {
				t.Fatalf("creating fallback registry: %v", err)
			}
			ksFB := auth.NewKeyStore(cfgFB.Auth)
			vpFB := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vpFB.SetTenantStore(tenants)
			srvFB := New(cfgFB, "", regFB, pipeline.NewEngine(authplugin.New(ksFB, true), vpFB), ksFB, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srvFB)
			srvFB.ready.Store(true)

			recFB := g3PostMessages(srvFB, lowBody, hdrs)
			if recFB.Code != http.StatusOK {
				t.Fatalf("renamed model fallback status=%d body=%s, want 200", recFB.Code, recFB.Body.String())
			}
			fbReqs := fbUp.snapshot()
			if len(fbReqs) != 2 {
				t.Fatalf("renamed model fallback upstream calls=%d, want 2", len(fbReqs))
			}
			if _, has0, _, _, hasCfg0 := geminiThinkingDetails(fbReqs[0].Body); hasCfg0 || has0 {
				t.Fatalf("hop 0 (fast -> gemini-3.8 reasoning=false) should send no thinkingConfig, got %v", fbReqs[0].Body)
			}
			lvl1, has1, inc1, _, _ := geminiThinkingDetails(fbReqs[1].Body)
			if !has1 || lvl1 != "low" || inc1 {
				t.Fatalf("hop 1 (gemini-3.7 enabled) level=(%q,%v) inc=%v, want low without summaries", lvl1, has1, inc1)
			}
		})

		t.Run(fmt.Sprintf("direct_prefix_stripped_reasoning_disabled/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "internal-org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      up.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"gemini-3.8-flash"},
				AutoDiscover: &off,
			}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"vertex_ai/gemini-3.8-flash": {
					{Provider: "vertex", Priority: 1, ModelOverride: "gemini-3.8-flash"},
				},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"vertex_ai/gemini-3.8-flash": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}
			lowBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLow := g3PostMessages(srv, lowBody, hdrs)
			if recLow.Code != http.StatusOK {
				t.Fatalf("prefix-stripped effort=low with org reasoning=false: status=%d body=%s, want 200", recLow.Code, recLow.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("prefix-stripped effort=low upstream calls=%d, want 1", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("prefix-stripped effort=low with org reasoning=false must not re-inject thinkingConfig at dispatch, got %v", reqs[0].Body)
			}
		})

		t.Run(fmt.Sprintf("resolution_fallback_routed_model_reasoning_disabled/stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      gemUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"unused-model"},
				AutoDiscover: &off,
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"vertex": {
						APIKey:    "org-gem-key",
						APIFormat: "gemini",
						Models:    []string{"gemini-3.8-flash"},
						Enabled:   true,
					},
				},
				ModelMap: map[string]string{
					"vertex_ai/gemini-3.8-flash": "vertex",
				},
				Routing: &tenant.RoutingConfig{
					FallbackEnabled: true,
					ModelFallbacks: map[string][]string{
						"missing-primary": {"vertex_ai/gemini-3.8-flash"},
					},
				},
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"vertex_ai/gemini-3.8-flash": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			recorder := &contextPointerRecorder{}
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), recorder, vp)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}
			lowBody := fmt.Sprintf(`{"model":"missing-primary","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLow := g3PostMessages(srv, lowBody, hdrs)
			if recLow.Code != http.StatusOK {
				t.Fatalf("resolution fallback effort=low with org reasoning=false: status=%d body=%s, want 200", recLow.Code, recLow.Body.String())
			}
			seen := recorder.last()
			if seen.routedModel != "vertex_ai/gemini-3.8-flash" || seen.requestModel != "gemini-3.8-flash" {
				t.Fatalf("expected resolution fallback to set RoutedModel=vertex_ai/gemini-3.8-flash and Request.Model=gemini-3.8-flash, got routed=%q req=%q", seen.routedModel, seen.requestModel)
			}
			if seen.reasoningEffort != "" {
				t.Fatalf("first settle must clear reasoning_effort before pipeline when org disables reasoning on RoutedModel, got %q", seen.reasoningEffort)
			}
			reqs := gemUp.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("resolution fallback upstream calls=%d, want 1", len(reqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(reqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("resolution fallback effort=low with org reasoning=false should send no thinkingConfig, got %v", reqs[0].Body)
			}
		})

		t.Run(fmt.Sprintf("fallback_to_gemini3_reasoning_disabled/stream=%v", stream), func(t *testing.T) {
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			gemUp := newGemini3TestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "byok",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["openai"] = config.ProviderConfig{
				BaseURL:      oaiUp.srv.URL + "/v1",
				APIKey:       "test-key",
				APIFormat:    "openai",
				Models:       []string{"gpt-4o"},
				AutoDiscover: &off,
			}
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      gemUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash"},
				AutoDiscover: &off,
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"openai": {
						APIKey:    "org-oai-key",
						APIFormat: "openai",
						Models:    []string{"gpt-4o"},
						Enabled:   true,
					},
					"vertex": {
						APIKey:    "org-gem-key",
						APIFormat: "gemini",
						Models:    []string{"vertex_ai/gemini-3.8-flash"},
						Enabled:   true,
					},
				},
				Routing: &tenant.RoutingConfig{
					FallbackEnabled: true,
					Failover: &tenant.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					},
					ModelFallbacks: map[string][]string{
						"gpt-4o": {"vertex_ai/gemini-3.8-flash"},
					},
				},
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"vertex_ai/gemini-3.8-flash": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			recDrops := &metadataDropsRecorder{}
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp, recDrops)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}
			lowBody := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLow := g3PostMessages(srv, lowBody, hdrs)
			if recLow.Code != http.StatusOK {
				t.Fatalf("fallback effort=low with org reasoning=false: status=%d body=%s, want 200", recLow.Code, recLow.Body.String())
			}
			if gotHdr := recLow.Header().Get("x-agentcc-translation-drops"); strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("fallback effort=low (no thinking) header=%q, want no thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops.last(); strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("fallback effort=low (no thinking) metadata=%q, want no thinking_unsupported", gotMeta)
			}
			gemReqs := gemUp.snapshot()
			if len(gemReqs) != 1 {
				t.Fatalf("fallback effort=low vertex calls=%d, want 1", len(gemReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(gemReqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("fallback effort=low with org reasoning=false should send no thinkingConfig, got %v", gemReqs[0].Body)
			}

			lowThinkingBody := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLowThinking := g3PostMessages(srv, lowThinkingBody, hdrs)
			if recLowThinking.Code != http.StatusOK {
				t.Fatalf("fallback effort=low+thinking with org reasoning=false: status=%d body=%s, want 200", recLowThinking.Code, recLowThinking.Body.String())
			}
			if gotHdr := recLowThinking.Header().Get("x-agentcc-translation-drops"); !strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("fallback effort=low+thinking header=%q, want thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops.last(); !strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("fallback effort=low+thinking metadata=%q, want thinking_unsupported", gotMeta)
			}
			gemReqs = gemUp.snapshot()
			if len(gemReqs) != 2 {
				t.Fatalf("fallback effort=low+thinking vertex calls=%d, want 2", len(gemReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(gemReqs[1].Body); hasCfg || hasLvl {
				t.Fatalf("fallback effort=low+thinking with org reasoning=false should send no thinkingConfig, got %v", gemReqs[1].Body)
			}

			highBody := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"high"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recHigh := g3PostMessages(srv, highBody, hdrs)
			if recHigh.Code != http.StatusOK {
				t.Fatalf("fallback effort=high with org reasoning=false: status=%d body=%s, want 200", recHigh.Code, recHigh.Body.String())
			}
			gemReqs = gemUp.snapshot()
			if len(gemReqs) != 3 {
				t.Fatalf("fallback effort=high should reach vertex, got %d", len(gemReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(gemReqs[2].Body); hasCfg || hasLvl {
				t.Fatalf("fallback effort=high should send no level, got %v", gemReqs[2].Body)
			}
		})

		t.Run(fmt.Sprintf("fallback_disabled_gemini3_to_enabled_gemini3_restores_low/stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, func(model string, _ int) bool {
				return model == "gemini-3.8-flash"
			})
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "byok",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      gemUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash", "vertex_ai/gemini-3.7-flash"},
				AutoDiscover: &off,
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"vertex": {
						APIKey:    "org-gem-key",
						APIFormat: "gemini",
						Models:    []string{"vertex_ai/gemini-3.8-flash", "vertex_ai/gemini-3.7-flash"},
						Enabled:   true,
					},
				},
				Routing: &tenant.RoutingConfig{
					FallbackEnabled: true,
					Failover: &tenant.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					},
					ModelFallbacks: map[string][]string{
						"vertex_ai/gemini-3.8-flash": {"vertex_ai/gemini-3.7-flash"},
					},
				},
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"vertex_ai/gemini-3.8-flash": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}
			body := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			reqs := gemUp.snapshot()
			if len(reqs) != 2 {
				t.Fatalf("vertex calls=%d, want 2", len(reqs))
			}
			if _, has0, _, _, hasCfg0 := geminiThinkingDetails(reqs[0].Body); hasCfg0 || has0 {
				t.Fatalf("hop 0 (gemini-3.8 reasoning=false): expected no thinkingConfig, got %v", reqs[0].Body)
			}
			lvl1, has1, inc1, _, _ := geminiThinkingDetails(reqs[1].Body)
			if !has1 || lvl1 != "low" || inc1 {
				t.Fatalf("hop 1 (gemini-3.7 enabled): level=(%q,%v) inc=%v, want low without summaries", lvl1, has1, inc1)
			}
		})

		t.Run(fmt.Sprintf("provider_failover_to_gemini3_reasoning_disabled/stream=%v", stream), func(t *testing.T) {
			newFailoverServer := func() (*Server, *openaiTestUpstream, *gemini3TestUpstream, *metadataDropsRecorder) {
				oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
				gemUp := newGemini3TestUpstream(t, nil)
				off := false
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{{
					Name:     "internal-org-key",
					Key:      apiKey,
					Owner:    orgID,
					KeyType:  "internal",
					Metadata: map[string]string{"org_id": orgID},
				}}
				cfg.Providers["openai-primary"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Providers["vertex-backup"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"vertex_ai/gemini-3.8-flash", "gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"gpt-4o": {
						{Provider: "openai-primary", Priority: 1},
						{Provider: "vertex-backup", Priority: 2, ModelOverride: "vertex_ai/gemini-3.8-flash"},
					},
				}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatalf("creating registry: %v", err)
				}
				keyStore := auth.NewKeyStore(cfg.Auth)
				db := testModelDBPtr()
				tenants := tenant.NewStore()
				reasoningOff := false
				tenants.Set(orgID, &tenant.OrgConfig{
					ModelDatabase: &tenant.ModelDatabaseOrgConfig{
						Overrides: map[string]*tenant.ModelOverrideOrgConfig{
							"vertex_ai/gemini-3.8-flash": {
								Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
							},
						},
					},
				})
				vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
				vp.SetTenantStore(tenants)
				recDrops := &metadataDropsRecorder{}
				engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp, recDrops)
				srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
				releaseTestServer(t, srv)
				srv.ready.Store(true)
				return srv, oaiUp, gemUp, recDrops
			}

			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}

			srv1, oaiUp1, gemUp1, recDrops1 := newFailoverServer()
			lowBody := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLow := g3PostMessages(srv1, lowBody, hdrs)
			if recLow.Code != http.StatusOK {
				t.Fatalf("failover effort=low with org reasoning=false: status=%d body=%s, want 200", recLow.Code, recLow.Body.String())
			}
			if gotHdr := recLow.Header().Get("x-agentcc-translation-drops"); strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("failover effort=low (no thinking) header=%q, want no thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops1.last(); strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("failover effort=low (no thinking) metadata=%q, want no thinking_unsupported", gotMeta)
			}
			if len(oaiUp1.snapshot()) != 1 {
				t.Fatalf("failover effort=low openai-primary calls=%d, want 1", len(oaiUp1.snapshot()))
			}
			gemReqs := gemUp1.snapshot()
			if len(gemReqs) != 1 {
				t.Fatalf("failover effort=low vertex calls=%d, want 1", len(gemReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(gemReqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("failover effort=low with org reasoning=false should send no thinkingConfig, got %v", gemReqs[0].Body)
			}

			srv2, oaiUp2, gemUp2, recDrops2 := newFailoverServer()
			lowThinkingBody := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"hi"}]}`, stream)
			recLowThinking := g3PostMessages(srv2, lowThinkingBody, hdrs)
			if recLowThinking.Code != http.StatusOK {
				t.Fatalf("failover effort=low+thinking with org reasoning=false: status=%d body=%s, want 200", recLowThinking.Code, recLowThinking.Body.String())
			}
			if gotHdr := recLowThinking.Header().Get("x-agentcc-translation-drops"); !strings.Contains(gotHdr, "thinking_unsupported") {
				t.Fatalf("failover effort=low+thinking header=%q, want thinking_unsupported", gotHdr)
			}
			if gotMeta := recDrops2.last(); !strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("failover effort=low+thinking metadata=%q, want thinking_unsupported", gotMeta)
			}
			if len(oaiUp2.snapshot()) != 1 {
				t.Fatalf("failover effort=low+thinking openai-primary calls=%d, want 1", len(oaiUp2.snapshot()))
			}
			gemReqs = gemUp2.snapshot()
			if len(gemReqs) != 1 {
				t.Fatalf("failover effort=low+thinking vertex calls=%d, want 1", len(gemReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(gemReqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("failover effort=low+thinking with org reasoning=false should send no thinkingConfig, got %v", gemReqs[0].Body)
			}
		})

		t.Run(fmt.Sprintf("provider_failover_disabled_gemini3_to_enabled_gemini3_restores_low/stream=%v", stream), func(t *testing.T) {
			hdrs := map[string]string{"Authorization": "Bearer " + apiKey}

			// 1) Provider-scoped override on vertex-off (Priority 1, fails 503) -> vertex-on (Priority 2, enabled):
			// hop 0 gets no thinkingConfig, hop 1 restores thinkingLevel="low" without summaries.
			gemOffUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			gemOnUp := newGemini3TestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "internal-org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg.Providers["vertex-off"] = config.ProviderConfig{
				BaseURL:      gemOffUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash", "gemini-3.8-flash"},
				AutoDiscover: &off,
			}
			cfg.Providers["vertex-on"] = config.ProviderConfig{
				BaseURL:      gemOnUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.8-flash", "gemini-3.8-flash"},
				AutoDiscover: &off,
			}
			cfg.Routing.DefaultStrategy = "cost-optimized"
			cfg.Routing.Failover = config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   2,
				OnStatusCodes: []int{503},
			}
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"vertex_ai/gemini-3.8-flash": {
					{Provider: "vertex-off", Priority: 1},
					{Provider: "vertex-on", Priority: 2},
				},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			db := testModelDBPtr()
			tenants := tenant.NewStore()
			reasoningOff := false
			tenants.Set(orgID, &tenant.OrgConfig{
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"vertex-off/vertex_ai/gemini-3.8-flash": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp.SetTenantStore(tenants)
			engine := pipeline.NewEngine(authplugin.New(keyStore, true), vp)
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			lowBody := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, lowBody, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("provider-scoped failover status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			offReqs := gemOffUp.snapshot()
			if len(offReqs) != 1 {
				t.Fatalf("vertex-off calls=%d, want 1", len(offReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(offReqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("hop 0 (vertex-off reasoning=false) should send no thinkingConfig, got %v", offReqs[0].Body)
			}
			onReqs := gemOnUp.snapshot()
			if len(onReqs) != 1 {
				t.Fatalf("vertex-on calls=%d, want 1", len(onReqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(onReqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("hop 1 (vertex-on enabled) level=(%q,%v) inc=%v, want low without summaries", lvl, hasLvl, inc)
			}

			// 2) ModelOverride failover from gpt-4o (reasoning=false) -> vertex-on (gemini-3.7-flash enabled):
			// gpt-4o's reasoning=false override must not bleed onto gemini-3.7-flash.
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			gemOnUp2 := newGemini3TestUpstream(t, nil)
			cfg2 := config.DefaultConfig()
			cfg2.Auth.Enabled = true
			cfg2.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "internal-org-key",
				Key:      apiKey,
				Owner:    orgID,
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": orgID},
			}}
			cfg2.Providers["openai-primary"] = config.ProviderConfig{
				BaseURL:      oaiUp.srv.URL + "/v1",
				APIKey:       "test-key",
				APIFormat:    "openai",
				Models:       []string{"gpt-4o"},
				AutoDiscover: &off,
			}
			cfg2.Providers["vertex-on"] = config.ProviderConfig{
				BaseURL:      gemOnUp2.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"vertex_ai/gemini-3.7-flash", "gemini-3.7-flash"},
				AutoDiscover: &off,
			}
			cfg2.Routing.DefaultStrategy = "round-robin"
			cfg2.Routing.Failover = config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   2,
				OnStatusCodes: []int{503},
			}
			cfg2.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"gpt-4o": {
					{Provider: "openai-primary", Priority: 1},
					{Provider: "vertex-on", Priority: 2, ModelOverride: "vertex_ai/gemini-3.7-flash"},
				},
			}
			registry2, err := providers.NewRegistry(cfg2)
			if err != nil {
				t.Fatalf("creating registry2: %v", err)
			}
			keyStore2 := auth.NewKeyStore(cfg2.Auth)
			tenants2 := tenant.NewStore()
			tenants2.Set(orgID, &tenant.OrgConfig{
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{
					Overrides: map[string]*tenant.ModelOverrideOrgConfig{
						"gpt-4o": {
							Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
						},
					},
				},
			})
			vp2 := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
			vp2.SetTenantStore(tenants2)
			engine2 := pipeline.NewEngine(authplugin.New(keyStore2, true), vp2)
			srv2 := New(cfg2, "", registry2, engine2, keyStore2, nil, nil, nil, db, tenants2, nil)
			releaseTestServer(t, srv2)
			srv2.ready.Store(true)

			oaiBody := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec2 := g3PostMessages(srv2, oaiBody, hdrs)
			if rec2.Code != http.StatusOK {
				t.Fatalf("gpt-4o -> gemini-3.7 failover status=%d body=%s, want 200", rec2.Code, rec2.Body.String())
			}
			if len(oaiUp.snapshot()) != 1 {
				t.Fatalf("openai-primary calls=%d, want 1", len(oaiUp.snapshot()))
			}
			onReqs2 := gemOnUp2.snapshot()
			if len(onReqs2) != 1 {
				t.Fatalf("vertex-on calls=%d, want 1", len(onReqs2))
			}
			lvl2, hasLvl2, inc2, _, _ := geminiThinkingDetails(onReqs2[0].Body)
			if !hasLvl2 || lvl2 != "low" || inc2 {
				t.Fatalf("gpt-4o(reasoning=false) -> gemini-3.7(enabled): level=(%q,%v) inc=%v, want low without summaries", lvl2, hasLvl2, inc2)
			}
		})
	}
}

type metadataDropsRecorder struct {
	mu    sync.Mutex
	drops []string
}

func (r *metadataDropsRecorder) Name() string  { return "metadata-drops-recorder" }
func (r *metadataDropsRecorder) Priority() int { return 90 }
func (r *metadataDropsRecorder) ProcessRequest(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (r *metadataDropsRecorder) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	r.mu.Lock()
	r.drops = append(r.drops, rc.Metadata["translation_drops"])
	r.mu.Unlock()
	return pipeline.ResultContinue()
}
func (r *metadataDropsRecorder) last() string {
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.drops) == 0 {
		return ""
	}
	return r.drops[len(r.drops)-1]
}

func TestAnthropicMessages_FallbackRetainsTranslationDropsMetadataOnNonGemini3(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			oaiUp := newOpenAITestUpstream(t, nil)
			off := false
			cfg := config.DefaultConfig()
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      gemUp.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"gemini-3.8-flash"},
				AutoDiscover: &off,
			}
			cfg.Providers["openai"] = config.ProviderConfig{
				BaseURL:      oaiUp.srv.URL + "/v1",
				APIKey:       "test-key",
				APIFormat:    "openai",
				Models:       []string{"gpt-4o"},
				AutoDiscover: &off,
			}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   2,
				OnStatusCodes: []int{503},
			}
			cfg.Routing.ModelFallbacks = map[string][]string{
				"gemini-3.8-flash": {"gpt-4o"},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			recDrops := &metadataDropsRecorder{}
			srv := New(cfg, "", registry, pipeline.NewEngine(recDrops), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"hi"}]}`, stream)
			rec := g3PostMessages(srv, body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
			}
			oaiReqs := oaiUp.snapshot()
			if len(oaiReqs) != 1 {
				t.Fatalf("openai calls=%d, want 1", len(oaiReqs))
			}
			if eff, ok := oaiReqs[0].Body["reasoning_effort"]; ok {
				t.Fatalf("openai fallback should receive no reasoning_effort, got %v", eff)
			}
			if gotMeta := recDrops.last(); !strings.Contains(gotMeta, "thinking_unsupported") {
				t.Fatalf("rc.Metadata[translation_drops]=%q, want thinking_unsupported preserved on non-Gemini-3 fallback", gotMeta)
			}
			if gotHdr := rec.Header().Get("x-agentcc-translation-drops"); !strings.Contains(gotHdr, "thinking_unsupported") || !strings.Contains(gotHdr, "effort_unsupported") {
				t.Fatalf("x-agentcc-translation-drops=%q, want thinking_unsupported and effort_unsupported", gotHdr)
			}
		})
	}
}

// The notes are those of the model that answered, not of the one asked first.
func TestAnthropicMessages_FallbackNamesOnlyWhatTheLastModelLost(t *testing.T) {
	const low, high = `"output_config":{"effort":"low"}`, `"output_config":{"effort":"high"}`
	for _, tc := range []struct {
		name, extra string
		allFail     bool
		wantLevel   string
		wantDrops   string
	}{
		{name: "effort sent", extra: low, wantLevel: "low"},
		{name: "effort sent, thinking lost", extra: low + `,"thinking":{"type":"enabled","budget_tokens":2048}`, wantLevel: "low", wantDrops: "thinking_unsupported"},
		{name: "effort lost", extra: high, wantDrops: "effort_unsupported"},
		{name: "effort sent, all fail", extra: low, allFail: true, wantLevel: "low"},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.name, stream), func(t *testing.T) {
				gemUp := newGemini3TestUpstream(t, func(string, int) bool { return tc.allFail })
				oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
				off := false
				cfg := config.DefaultConfig()
				cfg.Providers["vertex"] = config.ProviderConfig{BaseURL: gemUp.srv.URL, APIKey: "test-key", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}, AutoDiscover: &off}
				cfg.Providers["openai"] = config.ProviderConfig{BaseURL: oaiUp.srv.URL + "/v1", APIKey: "test-key", APIFormat: "openai", Models: []string{"gpt-4o"}, AutoDiscover: &off}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{503}}
				cfg.Routing.ModelFallbacks = map[string][]string{"gpt-4o": {"gemini-3.8-flash"}}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatalf("creating registry: %v", err)
				}
				recDrops := &metadataDropsRecorder{}
				srv := New(cfg, "", registry, pipeline.NewEngine(recDrops), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
				releaseTestServer(t, srv)
				srv.ready.Store(true)

				rec := g3PostMessages(srv, fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,%s,"messages":[{"role":"user","content":"hi"}]}`, stream, tc.extra), nil)
				if (rec.Code == http.StatusOK) == tc.allFail {
					t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
				}
				if len(oaiUp.snapshot()) == 0 {
					t.Fatal("the first model was not asked")
				}
				sent := gemUp.snapshot()
				if len(sent) == 0 {
					t.Fatal("the fallback model was not asked")
				}
				if level, _, _, _, _ := geminiThinkingDetails(sent[len(sent)-1].Body); level != tc.wantLevel {
					t.Fatalf("fallback model got level %q, want %q", level, tc.wantLevel)
				}
				if got := strings.Join(rec.Header().Values("x-agentcc-translation-drops"), ","); got != tc.wantDrops {
					t.Errorf("x-agentcc-translation-drops=%q, want %q", got, tc.wantDrops)
				}
				if got := recDrops.last(); got != tc.wantDrops {
					t.Errorf("rc.Metadata[translation_drops]=%q, want %q", got, tc.wantDrops)
				}
			})
		}
	}
}

// A stored answer is served without asking a model, so it may not name an effort that the
// fallback model which gave it did get.
func TestAnthropicMessages_StoredFallbackAnswerNamesNoEffortThatWasSent(t *testing.T) {
	const low = `"output_config":{"effort":"low"}`
	for _, tc := range []struct{ name, extra, wantDrops string }{
		{name: "effort sent", extra: low},
		{name: "effort sent, thinking lost", extra: low + `,"thinking":{"type":"enabled","budget_tokens":2048}`, wantDrops: "thinking_unsupported"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, nil)
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "cached", Key: cachedBridgeKey, Owner: "user", KeyType: "internal", Metadata: map[string]string{"org_id": "org-cache"}}}
			cfg.Providers["vertex"] = config.ProviderConfig{BaseURL: gemUp.srv.URL, APIKey: "test-key", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}, AutoDiscover: &off}
			cfg.Providers["openai"] = config.ProviderConfig{BaseURL: oaiUp.srv.URL + "/v1", APIKey: "test-key", APIFormat: "openai", Models: []string{"gpt-4o"}, AutoDiscover: &off}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{503}}
			cfg.Routing.ModelFallbacks = map[string][]string{"gpt-4o": {"gemini-3.8-flash"}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			store := tenant.NewStore()
			store.Set("org-cache", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
			recDrops := &metadataDropsRecorder{}
			engine := pipeline.NewEngine(recDrops, cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute))
			srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), store, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			for i, wantCache := range []string{"miss", "hit_exact"} {
				rec := askBridge(srv, "/v1/messages", `{"model":"gpt-4o","max_tokens":64,`+tc.extra+`,"messages":[{"role":"user","content":"hi"}]}`)
				if rec.Code != http.StatusOK || rec.Header().Get("x-agentcc-cache") != wantCache {
					t.Fatalf("request %d: status=%d cache=%q, want 200 %q", i+1, rec.Code, rec.Header().Get("x-agentcc-cache"), wantCache)
				}
				if got := strings.Join(rec.Header().Values("x-agentcc-translation-drops"), ","); got != tc.wantDrops {
					t.Errorf("request %d (%s): x-agentcc-translation-drops=%q, want %q", i+1, wantCache, got, tc.wantDrops)
				}
				if got := recDrops.last(); len(recDrops.drops) != i+1 || got != tc.wantDrops {
					t.Errorf("request %d (%s): rc.Metadata[translation_drops]=%q after %d answers, want %q", i+1, wantCache, got, len(recDrops.drops), tc.wantDrops)
				}
			}
			sent := gemUp.snapshot()
			if len(sent) != 1 {
				t.Fatalf("the fallback model was asked %d times, want once", len(sent))
			}
			if level, _, _, _, _ := geminiThinkingDetails(sent[0].Body); level != "low" {
				t.Fatalf("fallback model got level %q, want low", level)
			}
		})
	}
}

type capturedContextState struct {
	intent          models.MessagesThinkingIntent
	reasoningEffort string
	routedModel     string
	requestModel    string
	drops           []string
}

type contextPointerRecorder struct {
	mu      sync.Mutex
	records []capturedContextState
}

func (r *contextPointerRecorder) Name() string  { return "context-pointer-recorder" }
func (r *contextPointerRecorder) Priority() int { return 1 }

func (r *contextPointerRecorder) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	var effort, reqModel string
	if rc.Request != nil {
		reqModel = rc.Request.Model
		if rc.Request.Extra != nil {
			effort = string(rc.Request.Extra["reasoning_effort"])
		}
	}
	r.mu.Lock()
	r.records = append(r.records, capturedContextState{
		intent:          rc.MessagesThinkingIntent,
		reasoningEffort: effort,
		routedModel:     rc.RoutedModel,
		requestModel:    reqModel,
		drops:           slices.Clone(rc.TranslationDrops),
	})
	r.mu.Unlock()
	return pipeline.ResultContinue()
}

func (r *contextPointerRecorder) ProcessResponse(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (r *contextPointerRecorder) last() capturedContextState {
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.records) == 0 {
		return capturedContextState{}
	}
	return r.records[len(r.records)-1]
}

func TestAnthropicMessages_Gemini3ContextPoolReuseCarriesNothingOver(t *testing.T) {
	up := newGemini3TestUpstream(t, nil)
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers["vertex"] = config.ProviderConfig{
		BaseURL:      up.srv.URL,
		APIKey:       "test-key",
		APIFormat:    "gemini",
		Models:       []string{"gemini-3.8-flash"},
		AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	recorder := &contextPointerRecorder{}
	srv := New(cfg, "", registry, pipeline.NewEngine(recorder), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	rec1 := g3PostMessages(srv, `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"first"}]}`, nil)
	if rec1.Code != http.StatusOK {
		t.Fatalf("low req status=%d body=%s", rec1.Code, rec1.Body.String())
	}
	cap1 := recorder.last()
	if !cap1.intent.Active || !cap1.intent.AskedLow || cap1.intent.SentThinking {
		t.Fatalf("low req intent during call=%+v, want Active=true AskedLow=true SentThinking=false", cap1.intent)
	}
	if cap1.reasoningEffort != `"low"` {
		t.Fatalf("low req reasoning_effort during call=%q, want \"low\"", cap1.reasoningEffort)
	}

	reqs := up.snapshot()
	lvl0, has0, _, _, _ := geminiThinkingDetails(reqs[len(reqs)-1].Body)
	if !has0 || lvl0 != "low" {
		t.Fatalf("low req upstream level=(%q,%v), want low", lvl0, has0)
	}

	rec2 := g3PostMessages(srv, `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"with thinking"}]}`, nil)
	if rec2.Code != http.StatusOK {
		t.Fatalf("low+thinking status=%d body=%s", rec2.Code, rec2.Body.String())
	}
	cap2 := recorder.last()
	if !cap2.intent.Active || !cap2.intent.AskedLow || !cap2.intent.SentThinking {
		t.Fatalf("low+thinking intent during call=%+v, want Active=true AskedLow=true SentThinking=true", cap2.intent)
	}
	if cap2.reasoningEffort != `"low"` || !slices.Contains(cap2.drops, "thinking_unsupported") {
		t.Fatalf("low+thinking during call: effort=%q drops=%v, want \"low\" and thinking_unsupported", cap2.reasoningEffort, cap2.drops)
	}

	rec3 := g3PostMessages(srv, `{"model":"gemini-3.8-flash","max_tokens":64,"messages":[{"role":"user","content":"plain messages"}]}`, nil)
	if rec3.Code != http.StatusOK {
		t.Fatalf("plain messages status=%d body=%s", rec3.Code, rec3.Body.String())
	}
	cap3 := recorder.last()
	if cap3.intent != (models.MessagesThinkingIntent{Active: true}) || cap3.reasoningEffort != "" || len(cap3.drops) != 0 {
		t.Fatalf("follow-up Messages call carried over context state: %+v", cap3)
	}
	reqs = up.snapshot()
	if _, has1, _, _, hasCfg1 := geminiThinkingDetails(reqs[len(reqs)-1].Body); hasCfg1 || has1 {
		t.Fatalf("follow-up Messages call carried over thinkingConfig: %v", reqs[len(reqs)-1].Body)
	}

	rec4 := g3PostChat(srv, `{"model":"gemini-3.8-flash","max_tokens":64,"messages":[{"role":"user","content":"plain chat"}]}`, nil)
	if rec4.Code != http.StatusOK {
		t.Fatalf("plain chat status=%d body=%s", rec4.Code, rec4.Body.String())
	}
	cap4 := recorder.last()
	if cap4.intent != (models.MessagesThinkingIntent{}) || cap4.reasoningEffort != "" || len(cap4.drops) != 0 {
		t.Fatalf("follow-up Chat call carried over context state: %+v", cap4)
	}
	reqs = up.snapshot()
	if _, has2, _, _, hasCfg2 := geminiThinkingDetails(reqs[len(reqs)-1].Body); hasCfg2 || has2 {
		t.Fatalf("follow-up Chat call carried over thinkingConfig: %v", reqs[len(reqs)-1].Body)
	}
}
