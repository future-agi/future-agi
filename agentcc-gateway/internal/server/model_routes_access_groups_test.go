package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type upstreamCallRecord struct {
	path  string
	model string
}

type fakeModelUpstream struct {
	server *httptest.Server
	mu     sync.Mutex
	calls  []upstreamCallRecord
}

func newFakeModelUpstream(t *testing.T) *fakeModelUpstream {
	t.Helper()
	u := &fakeModelUpstream{}
	u.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost { // Startup connectivity probe.
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}

		var model string
		if strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/form-data") {
			if err := r.ParseMultipartForm(1 << 20); err == nil {
				model = r.FormValue("model")
			}
		} else {
			raw, _ := io.ReadAll(r.Body)
			var payload struct {
				Model string `json:"model"`
			}
			_ = json.Unmarshal(raw, &payload)
			model = payload.Model
		}

		u.mu.Lock()
		u.calls = append(u.calls, upstreamCallRecord{path: r.URL.Path, model: model})
		u.mu.Unlock()

		switch r.URL.Path {
		case "/v1/embeddings":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1]}],"model":"ok","usage":{"prompt_tokens":1,"total_tokens":1}}`))
		case "/v1/responses":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"resp_1","object":"response","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`))
		case "/v1/completions":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"cmpl_1","object":"text_completion","created":1,"model":"ok","choices":[{"index":0,"text":"ok","finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
		case "/v1/chat/completions":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"chatcmpl_1","object":"chat.completion","created":1,"model":"ok","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
		case "/v1/images/generations":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"created":1,"data":[{"url":"https://example.invalid/image.png"}]}`))
		case "/v1/audio/speech":
			w.Header().Set("Content-Type", "audio/mpeg")
			_, _ = w.Write([]byte("ID3audio"))
		case "/v1/audio/transcriptions", "/v1/audio/translations":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"text":"hello"}`))
		case "/v1/ocr":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"ocr","model":"ok","pages":[{"index":0,"markdown":"hello"}]}`))
		case "/v2/rerank":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"rk_1","results":[{"index":0,"relevance_score":0.9}]}`))
		case "/v1/messages":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"msg_1","type":"message","role":"assistant","model":"ok","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`))
		default:
			http.Error(w, "unexpected upstream path: "+r.URL.Path, http.StatusNotFound)
		}
	}))
	t.Cleanup(u.server.Close)
	return u
}

func (u *fakeModelUpstream) reset() {
	u.mu.Lock()
	u.calls = nil
	u.mu.Unlock()
}

func (u *fakeModelUpstream) snapshot() []upstreamCallRecord {
	u.mu.Lock()
	defer u.mu.Unlock()
	out := make([]upstreamCallRecord, len(u.calls))
	copy(out, u.calls)
	return out
}

func mustJSONString(t *testing.T, s string) string {
	t.Helper()
	b, err := json.Marshal(s)
	if err != nil {
		t.Fatalf("marshal string %q: %v", s, err)
	}
	return string(b)
}

func newModelRouteRequest(t *testing.T, route, model string) *http.Request {
	t.Helper()
	m := mustJSONString(t, model)
	var path string
	var body string
	switch route {
	case "embeddings":
		path = "/v1/embeddings"
		body = fmt.Sprintf(`{"model":%s,"input":"hello"}`, m)
	case "responses":
		path = "/v1/responses"
		body = fmt.Sprintf(`{"model":%s,"input":"hello"}`, m)
	case "completions":
		path = "/v1/completions"
		body = fmt.Sprintf(`{"model":%s,"prompt":"hello"}`, m)
	case "images":
		path = "/v1/images/generations"
		body = fmt.Sprintf(`{"model":%s,"prompt":"a tree"}`, m)
	case "speech":
		path = "/v1/audio/speech"
		body = fmt.Sprintf(`{"model":%s,"input":"hello","voice":"alloy"}`, m)
	case "speech_stream":
		path = "/v1/audio/speech/stream"
		body = fmt.Sprintf(`{"model":%s,"input":"hello","voice":"alloy"}`, m)
	case "transcriptions", "translations":
		var buf bytes.Buffer
		mw := multipart.NewWriter(&buf)
		part, err := mw.CreateFormFile("file", "clip.wav")
		if err != nil {
			t.Fatalf("create multipart file: %v", err)
		}
		if _, err := part.Write([]byte("audio")); err != nil {
			t.Fatalf("write multipart file: %v", err)
		}
		if err := mw.WriteField("model", model); err != nil {
			t.Fatalf("write multipart model: %v", err)
		}
		if err := mw.Close(); err != nil {
			t.Fatalf("close multipart writer: %v", err)
		}
		req := httptest.NewRequest(http.MethodPost, "/v1/audio/"+route, &buf)
		req.Header.Set("Content-Type", mw.FormDataContentType())
		return req
	case "rerank":
		path = "/v1/rerank"
		body = fmt.Sprintf(`{"model":%s,"query":"q","documents":["doc1"]}`, m)
	case "ocr":
		path = "/v1/ocr"
		body = fmt.Sprintf(`{"model":%s,"document":{"type":"document_url","document_url":"https://example.invalid/doc.pdf"}}`, m)
	case "chat":
		path = "/v1/chat/completions"
		body = fmt.Sprintf(`{"model":%s,"messages":[{"role":"user","content":"hi"}]}`, m)
	default:
		t.Fatalf("unknown route fixture %q", route)
	}
	req := httptest.NewRequest(http.MethodPost, path, bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	return req
}

// Every OpenAI-compatible model route resolves access-group aliases and checks
// the key's access groups before provider resolution, while leaving ungrouped
// keys unchanged.
func TestModelRoutesEnforceAccessGroups(t *testing.T) {
	const (
		groupedKey    = "sk-agentcc-routes-group-fixture"
		ungroupedKey  = "sk-agentcc-routes-open-fixture"
		allowed       = "gpt-allowed"
		outside       = "gpt-outside"
		rerankAllowed = "rerank-allowed"
		rerankOutside = "rerank-outside"
	)

	upstream := newFakeModelUpstream(t)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "routes-grouped",
			Key:      groupedKey,
			Owner:    "test-org",
			KeyType:  "internal",
			Metadata: map[string]string{"access_groups": "g1"},
		},
		{
			Name:    "routes-open",
			Key:     ungroupedKey,
			Owner:   "test-org",
			KeyType: "internal",
		},
	}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"g1": {
			Models: []string{allowed, rerankAllowed},
			Aliases: map[string]string{
				"inside-alias":         allowed,
				"outside-alias":        outside,
				"rerank-inside-alias":  rerankAllowed,
				"rerank-outside-alias": rerankOutside,
			},
		},
	}
	cfg.Providers["openai_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.server.URL,
		APIKey:    "provider-openai-key",
		APIFormat: "openai",
		Models:    []string{allowed, outside},
	}
	cfg.Providers["cohere_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.server.URL,
		APIKey:    "provider-cohere-key",
		APIFormat: "cohere",
		Models:    []string{rerankAllowed, rerankOutside},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	routes := []struct {
		name         string
		allowedModel string
		outsideModel string
		insideAlias  string
		outsideAlias string
	}{
		{"embeddings", allowed, outside, "inside-alias", "outside-alias"},
		{"responses", allowed, outside, "inside-alias", "outside-alias"},
		{"completions", allowed, outside, "inside-alias", "outside-alias"},
		{"images", allowed, outside, "inside-alias", "outside-alias"},
		{"speech", allowed, outside, "inside-alias", "outside-alias"},
		{"speech_stream", allowed, outside, "inside-alias", "outside-alias"},
		{"transcriptions", allowed, outside, "inside-alias", "outside-alias"},
		{"translations", allowed, outside, "inside-alias", "outside-alias"},
		{"rerank", rerankAllowed, rerankOutside, "rerank-inside-alias", "rerank-outside-alias"},
		{"ocr", allowed, outside, "inside-alias", "outside-alias"},
	}

	for _, rt := range routes {
		cases := []struct {
			name      string
			key       string
			model     string
			wantAllow bool
			wantModel string
		}{
			{"outside model", groupedKey, rt.outsideModel, false, ""},
			{"alias to outside model", groupedKey, rt.outsideAlias, false, ""},
			{"inside model", groupedKey, rt.allowedModel, true, rt.allowedModel},
			{"alias to inside model", groupedKey, rt.insideAlias, true, rt.allowedModel},
			{"ungrouped key outside model", ungroupedKey, rt.outsideModel, true, rt.outsideModel},
		}
		for _, tc := range cases {
			t.Run(rt.name+"/"+tc.name, func(t *testing.T) {
				upstream.reset()
				req := newModelRouteRequest(t, rt.name, tc.model)
				req.Header.Set("Authorization", "Bearer "+tc.key)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)

				calls := upstream.snapshot()
				if !tc.wantAllow {
					if w.Code != http.StatusForbidden {
						t.Fatalf("status=%d, want 403; body=%s", w.Code, w.Body.String())
					}
					if !strings.Contains(w.Body.String(), "is not available for this API key") {
						t.Errorf("unexpected denial body: %s", w.Body.String())
					}
					if len(calls) != 0 {
						t.Errorf("denied request reached upstream: %+v", calls)
					}
					return
				}
				if w.Code != http.StatusOK {
					t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
				}
				if len(calls) != 1 {
					t.Fatalf("upstream calls = %d, want 1 (%+v)", len(calls), calls)
				}
				if calls[0].model != tc.wantModel {
					t.Errorf("upstream model = %q, want %q", calls[0].model, tc.wantModel)
				}
			})
		}
	}
}

// When a caller's provider prefix chooses no provider and falls back to the
// sole configured provider, every OpenAI-compatible route and chat enforces
// the qualified-name rule so a wildcard on the prefix cannot reach an outside
// model.
func TestModelRoutesAndChatQualifiedModelFallback(t *testing.T) {
	const (
		groupedKey   = "sk-agentcc-qualified-grouped"
		ungroupedKey = "sk-agentcc-qualified-open"
	)

	suites := []struct {
		name       string
		providerID string
		apiFormat  string
		allowed    string
		outside    string
		routes     []string
	}{
		{
			name:       "openai_routes",
			providerID: "openai_fixture",
			apiFormat:  "openai",
			allowed:    "gpt-allowed",
			outside:    "gpt-outside",
			routes: []string{
				"embeddings", "responses", "completions", "images",
				"speech", "speech_stream", "transcriptions", "translations", "ocr",
			},
		},
		{
			name:       "rerank",
			providerID: "cohere_fixture",
			apiFormat:  "cohere",
			allowed:    "rerank-allowed",
			outside:    "rerank-outside",
			routes:     []string{"rerank"},
		},
		{
			name:       "chat",
			providerID: "anthropic_fixture",
			apiFormat:  "anthropic",
			allowed:    "claude-allowed",
			outside:    "claude-outside",
			routes:     []string{"chat"},
		},
	}

	for _, suite := range suites {
		t.Run(suite.name, func(t *testing.T) {
			upstream := newFakeModelUpstream(t)
			fakePrefix := suite.allowed + "-x"
			listedSlash := "vendor/" + suite.outside

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{
				{
					Name:     "qualified-grouped",
					Key:      groupedKey,
					Owner:    "test-org",
					KeyType:  "internal",
					Metadata: map[string]string{"access_groups": "g1"},
				},
				{
					Name:    "qualified-open",
					Key:     ungroupedKey,
					Owner:   "test-org",
					KeyType: "internal",
				},
			}
			cfg.Routing.AccessGroups = config.AccessGroupsConfig{
				"g1": {Models: []string{
					suite.allowed + "*",
					suite.providerID + "/" + suite.allowed + "*",
					suite.providerID + "/" + suite.outside,
					listedSlash,
				}},
			}
			cfg.Providers[suite.providerID] = config.ProviderConfig{
				BaseURL:   upstream.server.URL,
				APIKey:    "provider-key",
				APIFormat: suite.apiFormat,
				Models:    []string{suite.allowed, suite.outside, listedSlash},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			srv.ready.Store(true)

			forgedConfigured := `{"model_map_matched":"` + fakePrefix + "/" + suite.outside +
				`","org_provider_model_match":"` + fakePrefix + "/" + suite.outside + `"}`

			cases := []struct {
				name      string
				model     string
				key       string
				meta      string
				wantAllow bool
			}{
				{"unknown prefix before outside model", fakePrefix + "/" + suite.outside, groupedKey, "", false},
				{"unknown prefix before inside model", fakePrefix + "/" + suite.allowed, groupedKey, "", false},
				{"forged metadata claiming configured", fakePrefix + "/" + suite.outside, groupedKey, forgedConfigured, false},
				{"extra slash after resolved provider", suite.providerID + "/" + fakePrefix + "/" + suite.outside, groupedKey, "", false},
				{"resolved provider as prefix", suite.providerID + "/" + suite.outside, groupedKey, "", true},
				{"qualified name listed by provider", listedSlash, groupedKey, "", true},
				{"ungrouped key unchanged", fakePrefix + "/" + suite.outside, ungroupedKey, "", true},
			}

			for _, route := range suite.routes {
				for _, tc := range cases {
					t.Run(route+"/"+tc.name, func(t *testing.T) {
						upstream.reset()
						req := newModelRouteRequest(t, route, tc.model)
						req.Header.Set("Authorization", "Bearer "+tc.key)
						if tc.meta != "" {
							req.Header.Set("x-agentcc-metadata", tc.meta)
						}
						w := httptest.NewRecorder()
						srv.httpServer.Handler.ServeHTTP(w, req)

						calls := upstream.snapshot()
						if !tc.wantAllow {
							if w.Code != http.StatusForbidden && w.Code != http.StatusNotFound {
								t.Fatalf("status=%d, want 403 or 404; body=%s", w.Code, w.Body.String())
							}
							if w.Code == http.StatusForbidden && !strings.Contains(w.Body.String(), "is not available for this API key") {
								t.Errorf("unexpected denial body: %s", w.Body.String())
							}
							if len(calls) != 0 {
								t.Errorf("denied request reached upstream: %+v", calls)
							}
							return
						}
						if w.Code != http.StatusOK {
							t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
						}
						if len(calls) != 1 {
							t.Errorf("upstream calls = %d, want 1 (%+v)", len(calls), calls)
						}
					})
				}
			}
		})
	}
}

// Provider locking on /v1/chat/completions must not allow a caller to pair an
// unmatched prefix (or a slash-named model listed only on another provider)
// with a locked provider that strips prefixes before forwarding upstream.
func TestChatProviderLockQualifiedModelAccess(t *testing.T) {
	const (
		groupedKey   = "sk-agentcc-chat-lock-grouped"
		ungroupedKey = "sk-agentcc-chat-lock-open"
	)

	upstream := newFakeModelUpstream(t)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "chat-lock-grouped",
			Key:      groupedKey,
			Owner:    "test-org",
			KeyType:  "internal",
			Metadata: map[string]string{"access_groups": "g1"},
		},
		{
			Name:    "chat-lock-open",
			Key:     ungroupedKey,
			Owner:   "test-org",
			KeyType: "internal",
		},
	}
	cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"g1": {Models: []string{
			"claude-allowed*",
			"meta-llama/*",
			"anthropic_fixture/claude-outside",
		}},
	}
	cfg.Providers["anthropic_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.server.URL,
		APIKey:    "provider-anthropic-key",
		APIFormat: "anthropic",
		Models:    []string{"claude-allowed", "claude-outside"},
	}
	cfg.Providers["together_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.server.URL,
		APIKey:    "provider-together-key",
		APIFormat: "openai",
		Models:    []string{"meta-llama/llama-outside"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	cases := []struct {
		name      string
		key       string
		model     string
		lock      string
		wantAllow bool
	}{
		{"locked provider with unknown wildcard prefix", groupedKey, "claude-allowed-x/claude-outside", "anthropic_fixture", false},
		{"locked provider with other provider slash model", groupedKey, "meta-llama/llama-outside", "anthropic_fixture", false},
		{"unlocked listed slash model resolves to listing provider", groupedKey, "meta-llama/llama-outside", "", true},
		{"locked provider matching caller prefix", groupedKey, "anthropic_fixture/claude-outside", "anthropic_fixture", true},
		{"ungrouped key with locked provider", ungroupedKey, "anthropic_fixture/claude-outside", "anthropic_fixture", true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			upstream.reset()
			req := newModelRouteRequest(t, "chat", tc.model)
			req.Header.Set("Authorization", "Bearer "+tc.key)
			if tc.lock != "" {
				req.Header.Set("x-agentcc-provider-lock", tc.lock)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			calls := upstream.snapshot()
			if !tc.wantAllow {
				if w.Code != http.StatusForbidden && w.Code != http.StatusNotFound {
					t.Fatalf("status=%d, want 403 or 404; body=%s", w.Code, w.Body.String())
				}
				if w.Code == http.StatusForbidden && !strings.Contains(w.Body.String(), "is not available for this API key") {
					t.Errorf("unexpected denial body: %s", w.Body.String())
				}
				if len(calls) != 0 {
					t.Errorf("denied request reached upstream: %+v", calls)
				}
				return
			}
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}
			if len(calls) != 1 {
				t.Errorf("upstream calls = %d, want 1 (%+v)", len(calls), calls)
			}
		})
	}
}
