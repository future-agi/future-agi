package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

const genAICallerKeyFixture = "sk-agentcc-genai-caller-fixture"

// The native GenAI route takes the caller's gateway key in x-goog-api-key or
// ?key=. Google gets the provider's configured key in its place, never the
// caller's, and of the caller's x-goog-* headers only the allowlisted ones.
func TestGenAINativeSendsProviderKeyNotCallerKey(t *testing.T) {
	var mu sync.Mutex
	var upstreamHeader http.Header
	var upstreamURL string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost { // Startup connectivity probe.
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		mu.Lock()
		upstreamHeader, upstreamURL = r.Header.Clone(), r.URL.String()
		mu.Unlock()
		if strings.HasSuffix(r.URL.Path, ":streamGenerateContent") {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"candidates\":[]}\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"candidates":[]}`))
	}))
	defer upstream.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "genai-caller",
		Key:     genAICallerKeyFixture,
		Owner:   "test-org",
		KeyType: "internal",
	}}
	cfg.Providers["google_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "provider-google-key",
		APIFormat: "gemini",
		Models:    []string{"gemini-3.8-flash"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	for _, tc := range []struct {
		name, action string
		viaQuery     bool
	}{
		{"header/generate", "generateContent", false},
		{"header/stream", "streamGenerateContent", false},
		{"header/countTokens", "countTokens", false},
		{"header/embed", "embedContent", false},
		{"query/generate", "generateContent", true},
		{"query/stream", "streamGenerateContent", true},
		{"query/countTokens", "countTokens", true},
		{"query/embed", "embedContent", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mu.Lock()
			upstreamHeader, upstreamURL = nil, ""
			mu.Unlock()

			target := "/v1beta/models/gemini-3.8-flash:" + tc.action
			if tc.viaQuery {
				target += "?key=" + genAICallerKeyFixture
			}
			req := httptest.NewRequest(http.MethodPost, target,
				bytes.NewBufferString(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`))
			req.Header.Set("Content-Type", "application/json")
			if !tc.viaQuery {
				req.Header.Set("X-Goog-Api-Key", genAICallerKeyFixture)
			}
			req.Header.Set("X-Goog-Api-Client", "genai-py/1.0")
			req.Header.Set("X-Goog-User-Project", "caller-project")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}

			mu.Lock()
			defer mu.Unlock()
			if upstreamHeader == nil {
				t.Fatal("request never reached the upstream")
			}
			if got := upstreamHeader.Get("X-Goog-Api-Key"); got != "provider-google-key" {
				t.Errorf("upstream X-Goog-Api-Key = %q, want the provider key", got)
			}
			if got := upstreamHeader.Get("X-Goog-Api-Client"); got != "genai-py/1.0" {
				t.Errorf("upstream X-Goog-Api-Client = %q, want it forwarded", got)
			}
			if got := upstreamHeader.Get("X-Goog-User-Project"); got != "" {
				t.Errorf("upstream X-Goog-User-Project = %q, want it not forwarded", got)
			}
			if strings.Contains(upstreamURL, genAICallerKeyFixture) {
				t.Errorf("upstream URL %q carries the caller's key", upstreamURL)
			}
			for name, values := range upstreamHeader {
				if strings.Contains(strings.Join(values, ","), genAICallerKeyFixture) {
					t.Errorf("upstream header %s carries the caller's key", name)
				}
			}
		})
	}
}
