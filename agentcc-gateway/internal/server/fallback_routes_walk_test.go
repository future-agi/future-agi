package server

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// routeFallbackUpstream records the model sent on every route family and
// returns a valid wire response containing "served:<model>" for each endpoint.
func routeFallbackUpstream(t *testing.T) (*httptest.Server, *fallbackUpstream) {
	t.Helper()
	up := &fallbackUpstream{}
	record := func(model string) {
		up.mu.Lock()
		up.models = append(up.models, model)
		up.mu.Unlock()
	}
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		path := r.URL.Path
		switch {
		case strings.HasPrefix(path, "/v1beta/models/"):
			spec := strings.TrimPrefix(path, "/v1beta/models/")
			model, action, _ := strings.Cut(spec, ":")
			record(model)
			switch action {
			case "streamGenerateContent":
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"served:%s\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":1,\"candidatesTokenCount\":1,\"totalTokenCount\":2}}\n\n", model)
			case "embedContent":
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"embedding":{"values":[0.1,0.2]}}`)
			default:
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"served:%s"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":1,"totalTokenCount":2}}`, model)
			}

		case path == "/v1/audio/transcriptions" || path == "/v1/audio/translations":
			_ = r.ParseMultipartForm(1 << 20)
			model := r.FormValue("model")
			record(model)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			fmt.Fprintf(w, `{"text":"served:%s"}`, model)

		default:
			raw, _ := io.ReadAll(r.Body)
			var req struct {
				Model  string `json:"model"`
				Stream bool   `json:"stream"`
			}
			_ = json.Unmarshal(raw, &req)
			model := req.Model
			record(model)

			switch path {
			case "/v1/chat/completions":
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					w.WriteHeader(http.StatusOK)
					fmt.Fprintf(w, "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"served:%s\"},\"finish_reason\":null}]}\n\n", model, model)
					fmt.Fprintf(w, "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n", model)
					fmt.Fprint(w, "data: [DONE]\n\n")
					return
				}
				writeProbeResponse(w, false, "served:"+model)
			case "/v1/completions":
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"id":"cmpl-1","object":"text_completion","created":1,"model":%q,"choices":[{"index":0,"text":"served:%s","finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, model, model)
			case "/v1/embeddings":
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"model":%q,"usage":{"prompt_tokens":1,"total_tokens":1}}`, model)
			case "/v1/images/generations":
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"created":1,"data":[{"url":"https://example.com/served-%s.png"}]}`, model)
			case "/v1/audio/speech":
				w.Header().Set("Content-Type", "audio/mpeg")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, "served:%s", model)
			case "/v2/rerank":
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"id":"rr-1","results":[{"index":0,"relevance_score":0.9,"document":{"text":"served:%s"}}]}`, model)
			case "/v1/ocr":
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"model":%q,"pages":[{"index":0,"markdown":"served:%s"}],"usage_info":{"pages_processed":1}}`, model, model)
			case "/v1/responses":
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					w.WriteHeader(http.StatusOK)
					fmt.Fprintf(w, "event: response.created\ndata: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"in_progress\",\"model\":%q}}\n\n", model)
					fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":1,\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"completed\",\"model\":%q,\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"served:%s\"}]}],\"usage\":{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}}}\n\n", model, model)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"id":"resp_1","object":"response","status":"completed","model":%q,"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"served:%s"}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`, model, model)
			case "/v1/messages":
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					w.WriteHeader(http.StatusOK)
					fmt.Fprintf(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":%q,\"content\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":1}}}\n\n", model)
					fmt.Fprintf(w, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n")
					fmt.Fprintf(w, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"served:%s\"}}\n\n", model)
					fmt.Fprintf(w, "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n")
					fmt.Fprintf(w, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":1}}\n\n")
					fmt.Fprintf(w, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				fmt.Fprintf(w, `{"id":"msg_1","type":"message","role":"assistant","model":%q,"content":[{"type":"text","text":"served:%s"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`, model, model)
			default:
				w.WriteHeader(http.StatusNotFound)
			}
		}
	}))
	t.Cleanup(s.Close)
	return s, up
}

func newRouteFallbackServer(t *testing.T, format string, orgChains bool, chain []string, adjust func(*config.Config)) (*Server, *httptest.Server, *fallbackUpstream, *fallbackUpstream) {
	t.Helper()
	firstServer, first := routeFallbackUpstream(t)
	sharedServer, shared := routeFallbackUpstream(t)
	primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	t.Cleanup(primary.Close)

	cfg := probeConfig(primary.URL)
	cfg.Providers[firstFallbackHost] = config.ProviderConfig{
		BaseURL:   firstServer.URL,
		APIKey:    "test-key",
		APIFormat: format,
		Models:    []string{"fallback"},
	}
	cfg.Providers["shared"] = config.ProviderConfig{
		BaseURL:   sharedServer.URL,
		APIKey:    "test-key",
		APIFormat: format,
		Models:    []string{"allowed-fallback"},
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "synthetic",
		Key:      fallbackAdmissionKey,
		KeyType:  "internal",
		Metadata: map[string]string{"org_id": "fallback-org"},
	}}
	chains := map[string][]string{"missing": chain}
	orgCfg := &tenant.OrgConfig{}
	if orgChains {
		orgCfg.Routing = &tenant.RoutingConfig{ModelFallbacks: chains}
	} else {
		cfg.Routing.ModelFallbacks = chains
	}
	if adjust != nil {
		adjust(cfg)
	}
	tenants := tenant.NewStore()
	tenants.Set("fallback-org", orgCfg)

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenants, nil)
	t.Cleanup(func() {
		if srv.asyncWorker != nil {
			srv.asyncWorker.Stop()
		}
	})
	srv.ready.Store(true)
	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)
	return srv, gateway, first, shared
}

func doRouteRequest(t *testing.T, method, url, contentType string, body io.Reader, extraHeaders map[string]string) (int, http.Header, string) {
	t.Helper()
	req, err := http.NewRequest(method, url, body)
	if err != nil {
		t.Fatal(err)
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
	for k, v := range extraHeaders {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, resp.Header, string(raw)
}

func multipartAudioRequest(t *testing.T, model string) (string, *bytes.Buffer) {
	t.Helper()
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	fw, err := mw.CreateFormFile("file", "clip.wav")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := fw.Write([]byte("audio-bytes")); err != nil {
		t.Fatal(err)
	}
	if err := mw.WriteField("model", model); err != nil {
		t.Fatal(err)
	}
	if err := mw.Close(); err != nil {
		t.Fatal(err)
	}
	return mw.FormDataContentType(), &buf
}

// A refusal that applies only to the resolved fallback's provider recovers on
// another permitted provider for that same fallback model even when no later
// entry exists in the fallback chain.
func TestProviderOnlyFallbackRefusalRecoversWithoutLaterEntry(t *testing.T) {
	singleChain := []string{"fallback"}
	dualProvider := func(cfg *config.Config) {
		shared := cfg.Providers["shared"]
		shared.Models = []string{"fallback"}
		cfg.Providers["shared"] = shared
		cfg.Routing.DefaultStrategy = "least-latency"
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"fallback": {{Provider: firstFallbackHost}, {Provider: "shared"}},
		}
	}
	pinOrder := func(srv *Server) {
		srv.handlers.registry.Router().RecordLatency(firstFallbackHost, time.Millisecond)
		srv.handlers.registry.Router().RecordLatency("shared", 2*time.Millisecond)
	}

	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		t.Run("alternate provider admitted", func(t *testing.T) {
			srv, gateway, first, shared := newRouteFallbackServer(t, "openai", orgChains, singleChain, dualProvider)
			pinOrder(srv)
			withRolePermissions(srv, "models:missing", "models:fallback", "providers:shared")
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			if status != http.StatusOK || !strings.Contains(body, "served:fallback") {
				t.Fatalf("status=%d body=%s, want fallback served from alternate permitted provider", status, body)
			}
			if got := first.served(); len(got) != 0 {
				t.Fatalf("refused provider served %v", got)
			}
			if got := shared.served(); !slices.Equal(got, []string{"fallback"}) {
				t.Fatalf("permitted alternate provider served %v, want [fallback]", got)
			}
		})

		t.Run("no alternate provider permitted", func(t *testing.T) {
			srv, gateway, first, shared := newRouteFallbackServer(t, "openai", orgChains, singleChain, dualProvider)
			pinOrder(srv)
			withRolePermissions(srv, "models:missing", "models:fallback", "providers:probe")
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
				t.Fatalf("status=%d body=%s, want requested model 404", status, body)
			}
			assertNoFallbackDetail(t, body)
			for _, p := range []string{firstFallbackHost, "shared"} {
				if strings.Contains(body, p) {
					t.Errorf("error body names provider %q: %s", p, body)
				}
			}
			if got := append(first.served(), shared.served()...); len(got) != 0 {
				t.Fatalf("unpermitted providers served %v", got)
			}
		})

		t.Run("over-budget model still refused despite alternate provider", func(t *testing.T) {
			srv, gateway, first, shared := newRouteFallbackServer(t, "openai", orgChains, singleChain, dualProvider)
			pinOrder(srv)
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"fallback": 1}},
			})
			tracker.RecordSpend("", "", "", "fallback", nil, 5)
			srv.handlers.engine = pipeline.NewEngine(
				authplugin.New(srv.keyStore, true),
				rbacplugin.New(fallbackRoleStore("models:missing", "models:fallback", "providers:shared"), true),
				budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
			)
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
				t.Fatalf("status=%d body=%s, want requested model 404", status, body)
			}
			assertNoFallbackDetail(t, body)
			if got := append(first.served(), shared.served()...); len(got) != 0 {
				t.Fatalf("providers served over-budget fallback %v", got)
			}
		})
	})

	t.Run("non-chat route recovers without later chain entry", func(t *testing.T) {
		srv, gateway, first, shared := newRouteFallbackServer(t, "openai", false, singleChain, dualProvider)
		pinOrder(srv)
		withRolePermissions(srv, "models:missing", "models:fallback", "providers:shared")
		status, _, body := doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/embeddings", "application/json",
			strings.NewReader(`{"model":"missing","input":"probe"}`), nil)
		if status != http.StatusOK || !strings.Contains(body, `"model":"fallback"`) {
			t.Fatalf("status=%d body=%s, want embedding served from alternate provider", status, body)
		}
		if got := first.served(); len(got) != 0 {
			t.Fatalf("refused provider served %v", got)
		}
		if got := shared.served(); !slices.Equal(got, []string{"fallback"}) {
			t.Fatalf("permitted alternate provider served %v, want [fallback]", got)
		}
	})
}

// Every non-chat route family that resolves model fallbacks walks to a later
// permitted fallback when the resolved one is refused, and returns the
// requested model's own error when all candidates are refused.
func TestNonChatRoutesFallbackCandidateWalk(t *testing.T) {
	twoFallbacks := []string{"fallback", "allowed-fallback"}
	speechStreamNeedle := base64.StdEncoding.EncodeToString([]byte("served:allowed-fallback"))

	cases := []struct {
		name         string
		format       string
		orgChains    bool
		notFoundCode string
		wantInBody   string
		send         func(t *testing.T, gateway *httptest.Server) (int, http.Header, string)
	}{
		{
			name:         "messages/native-non-stream",
			format:       "anthropic",
			notFoundCode: "not_found_error",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/messages", "application/json",
					strings.NewReader(`{"model":"missing","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`), nil)
			},
		},
		{
			name:         "messages/native-stream",
			format:       "anthropic",
			notFoundCode: "not_found_error",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/messages", "application/json",
					strings.NewReader(`{"model":"missing","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`), nil)
			},
		},
		{
			name:         "messages/canonical-non-stream",
			format:       "openai",
			notFoundCode: "not_found_error",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/messages", "application/json",
					strings.NewReader(`{"model":"missing","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`), nil)
			},
		},
		{
			name:         "messages/canonical-stream",
			format:       "openai",
			notFoundCode: "not_found_error",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/messages", "application/json",
					strings.NewReader(`{"model":"missing","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`), nil)
			},
		},
		{
			name:         "completions/native",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/completions", "application/json",
					strings.NewReader(`{"model":"missing","prompt":"hi"}`), nil)
			},
		},
		{
			name:         "completions/canonical",
			format:       "anthropic",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/completions", "application/json",
					strings.NewReader(`{"model":"missing","prompt":"hi"}`), nil)
			},
		},
		{
			name:         "completions/stream",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/completions", "application/json",
					strings.NewReader(`{"model":"missing","prompt":"hi","stream":true}`), nil)
			},
		},
		{
			name:         "embeddings/global-chain",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   `"model":"allowed-fallback"`,
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/embeddings", "application/json",
					strings.NewReader(`{"model":"missing","input":"probe"}`), nil)
			},
		},
		{
			name:         "embeddings/org-chain",
			format:       "openai",
			orgChains:    true,
			notFoundCode: "model_not_found",
			wantInBody:   `"model":"allowed-fallback"`,
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/embeddings", "application/json",
					strings.NewReader(`{"model":"missing","input":"probe"}`), nil)
			},
		},
		{
			name:         "images",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served-allowed-fallback.png",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/images/generations", "application/json",
					strings.NewReader(`{"model":"missing","prompt":"a sunset"}`), nil)
			},
		},
		{
			name:         "audio/speech",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/audio/speech", "application/json",
					strings.NewReader(`{"model":"missing","input":"hello","voice":"alloy"}`), nil)
			},
		},
		{
			name:         "audio/speech-stream",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   speechStreamNeedle,
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/audio/speech/stream", "application/json",
					strings.NewReader(`{"model":"missing","input":"hello","voice":"alloy"}`), nil)
			},
		},
		{
			name:         "audio/transcriptions",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				ct, buf := multipartAudioRequest(t, "missing")
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/audio/transcriptions", ct, buf, nil)
			},
		},
		{
			name:         "audio/translations",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				ct, buf := multipartAudioRequest(t, "missing")
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/audio/translations", ct, buf, nil)
			},
		},
		{
			name:         "rerank",
			format:       "cohere",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/rerank", "application/json",
					strings.NewReader(`{"model":"missing","query":"q","documents":["d1"]}`), nil)
			},
		},
		{
			name:         "ocr",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/ocr", "application/json",
					strings.NewReader(`{"model":"missing","document":{"type":"document_url","document_url":"https://example.com/doc.pdf"}}`), nil)
			},
		},
		{
			name:         "responses/non-stream",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/responses", "application/json",
					strings.NewReader(`{"model":"missing","input":"hi"}`), nil)
			},
		},
		{
			name:         "responses/stream",
			format:       "openai",
			notFoundCode: "model_not_found",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/responses", "application/json",
					strings.NewReader(`{"model":"missing","input":"hi","stream":true}`), nil)
			},
		},
		{
			name:         "genai/native-generate",
			format:       "google",
			notFoundCode: "NOT_FOUND",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1beta/models/missing:generateContent", "application/json",
					strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`), nil)
			},
		},
		{
			name:         "genai/native-stream",
			format:       "google",
			notFoundCode: "NOT_FOUND",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1beta/models/missing:streamGenerateContent", "application/json",
					strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`), nil)
			},
		},
		{
			name:         "genai/native-embed",
			format:       "google",
			notFoundCode: "NOT_FOUND",
			wantInBody:   `"values":[0.1,0.2]`,
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1beta/models/missing:embedContent", "application/json",
					strings.NewReader(`{"content":{"parts":[{"text":"hi"}]}}`), nil)
			},
		},
		{
			name:         "genai/canonical-generate",
			format:       "openai",
			notFoundCode: "NOT_FOUND",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1beta/models/missing:generateContent", "application/json",
					strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`), nil)
			},
		},
		{
			name:         "genai/canonical-stream",
			format:       "openai",
			notFoundCode: "NOT_FOUND",
			wantInBody:   "served:allowed-fallback",
			send: func(t *testing.T, gateway *httptest.Server) (int, http.Header, string) {
				return doRouteRequest(t, http.MethodPost, gateway.URL+"/v1beta/models/missing:streamGenerateContent", "application/json",
					strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`), nil)
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Run("first refused later permitted served", func(t *testing.T) {
				srv, gateway, first, shared := newRouteFallbackServer(t, tc.format, tc.orgChains, twoFallbacks, nil)
				withRoleCheck(srv, "models:missing", "models:allowed-fallback")
				status, headers, body := tc.send(t, gateway)
				if status != http.StatusOK || !strings.Contains(body, tc.wantInBody) {
					t.Fatalf("status=%d body=%s, want 200 containing %q", status, body, tc.wantInBody)
				}
				if got := headers.Get("x-agentcc-provider"); got != "shared" {
					t.Errorf("x-agentcc-provider = %q, want shared", got)
				}
				if got := first.served(); len(got) != 0 {
					t.Fatalf("refused first candidate provider served %v", got)
				}
				if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
					t.Fatalf("permitted later candidate provider served %v, want [allowed-fallback]", got)
				}
			})

			t.Run("first provider refused later permitted served", func(t *testing.T) {
				srv, gateway, first, shared := newRouteFallbackServer(t, tc.format, tc.orgChains, twoFallbacks, nil)
				withRolePermissions(srv, "models:missing", "models:fallback", "models:allowed-fallback", "providers:shared")
				status, headers, body := tc.send(t, gateway)
				if status != http.StatusOK || !strings.Contains(body, tc.wantInBody) {
					t.Fatalf("status=%d body=%s, want 200 containing %q", status, body, tc.wantInBody)
				}
				if got := headers.Get("x-agentcc-provider"); got != "shared" {
					t.Errorf("x-agentcc-provider = %q, want shared", got)
				}
				if got := first.served(); len(got) != 0 {
					t.Fatalf("refused provider served %v", got)
				}
				if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
					t.Fatalf("permitted provider served %v, want [allowed-fallback]", got)
				}
			})

			t.Run("all refused returns requested model error", func(t *testing.T) {
				srv, gateway, first, shared := newRouteFallbackServer(t, tc.format, tc.orgChains, twoFallbacks, nil)
				withRoleCheck(srv, "models:missing")
				status, _, body := tc.send(t, gateway)
				if status != http.StatusNotFound || !strings.Contains(body, tc.notFoundCode) {
					t.Fatalf("status=%d body=%s, want 404 containing %q", status, body, tc.notFoundCode)
				}
				assertNoFallbackDetail(t, body)
				for _, p := range []string{firstFallbackHost, "shared"} {
					if strings.Contains(body, p) {
						t.Errorf("error body names provider %q: %s", p, body)
					}
				}
				if got := append(first.served(), shared.served()...); len(got) != 0 {
					t.Fatalf("refused providers served %v", got)
				}
			})
		})
	}
}

// Async jobs walk later permitted fallback candidates when the resolved one is
// refused, and fail with the requested model's own error when all are refused.
func TestAsyncWorkerFallbackCandidateWalk(t *testing.T) {
	twoFallbacks := []string{"fallback", "allowed-fallback"}

	pollAsync := func(t *testing.T, gateway *httptest.Server, jobID string) (string, string, string) {
		t.Helper()
		deadline := time.Now().Add(5 * time.Second)
		for {
			status, _, body := doRouteRequest(t, http.MethodGet, gateway.URL+"/v1/async/"+jobID, "", nil, nil)
			if status != http.StatusOK {
				t.Fatalf("GET /v1/async/%s status=%d body=%s", jobID, status, body)
			}
			var job struct {
				Status   string          `json:"status"`
				Response json.RawMessage `json:"response"`
				Error    json.RawMessage `json:"error"`
			}
			if err := json.Unmarshal([]byte(body), &job); err != nil {
				t.Fatalf("decode async job %s: %v", body, err)
			}
			if job.Status == "completed" || job.Status == "failed" {
				return job.Status, string(job.Response), string(job.Error)
			}
			if time.Now().After(deadline) {
				t.Fatalf("async job %s stayed %q after 5s", jobID, job.Status)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}

	submitAsync := func(t *testing.T, gateway *httptest.Server) string {
		t.Helper()
		status, _, body := doRouteRequest(t, http.MethodPost, gateway.URL+"/v1/chat/completions", "application/json",
			strings.NewReader(`{"model":"missing","messages":[{"role":"user","content":"probe"}]}`),
			map[string]string{"x-agentcc-async": "true"})
		if status != http.StatusAccepted {
			t.Fatalf("async submit status=%d body=%s, want 202", status, body)
		}
		var submitted struct {
			JobID string `json:"job_id"`
		}
		if err := json.Unmarshal([]byte(body), &submitted); err != nil || submitted.JobID == "" {
			t.Fatalf("decode async submit %s: %v", body, err)
		}
		return submitted.JobID
	}

	for _, orgChains := range []bool{false, true} {
		t.Run(fmt.Sprintf("org_chains=%t", orgChains), func(t *testing.T) {
			t.Run("first refused later permitted served", func(t *testing.T) {
				srv, gateway, first, shared := newRouteFallbackServer(t, "openai", orgChains, twoFallbacks, nil)
				withRoleCheck(srv, "models:missing", "models:allowed-fallback")
				jobID := submitAsync(t, gateway)
				jobStatus, respBody, errBody := pollAsync(t, gateway, jobID)
				if jobStatus != "completed" || !strings.Contains(respBody, "served:allowed-fallback") {
					t.Fatalf("job status=%q resp=%s err=%s, want completed with allowed-fallback", jobStatus, respBody, errBody)
				}
				if got := first.served(); len(got) != 0 {
					t.Fatalf("refused candidate served %v", got)
				}
				if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
					t.Fatalf("permitted candidate served %v, want [allowed-fallback]", got)
				}
			})

			t.Run("all refused fails with requested model error", func(t *testing.T) {
				srv, gateway, first, shared := newRouteFallbackServer(t, "openai", orgChains, twoFallbacks, nil)
				withRoleCheck(srv, "models:missing")
				jobID := submitAsync(t, gateway)
				jobStatus, respBody, errBody := pollAsync(t, gateway, jobID)
				if jobStatus != "failed" || !strings.Contains(errBody, "model_not_found") {
					t.Fatalf("job status=%q resp=%s err=%s, want failed with model_not_found", jobStatus, respBody, errBody)
				}
				assertNoFallbackDetail(t, errBody)
				for _, p := range []string{firstFallbackHost, "shared"} {
					if strings.Contains(errBody, p) {
						t.Errorf("async error body names provider %q: %s", p, errBody)
					}
				}
				if got := append(first.served(), shared.served()...); len(got) != 0 {
					t.Fatalf("refused providers served %v", got)
				}
			})
		})
	}
}
