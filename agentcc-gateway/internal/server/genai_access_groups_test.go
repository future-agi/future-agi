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

// The native GenAI route applies the key's access groups the way chat does: an
// alias is resolved first, and the resolved model must be inside a group.
func TestGenAINativeEnforcesAccessGroups(t *testing.T) {
	const (
		callerKey = "sk-agentcc-genai-group-fixture"
		allowed   = "gemini-3.8-flash"
		outside   = "gemini-3.8-pro"
	)

	var mu sync.Mutex
	var upstreamPaths []string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost { // Startup connectivity probe.
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		mu.Lock()
		upstreamPaths = append(upstreamPaths, r.URL.Path)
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
		Name:     "genai-group",
		Key:      callerKey,
		Owner:    "test-org",
		KeyType:  "internal",
		Metadata: map[string]string{"access_groups": "g1"},
	}}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"g1": {
			Models:  []string{allowed},
			Aliases: map[string]string{
				"inside-alias":  allowed,
				"outside-alias": outside,
			},
		},
	}
	cfg.Providers["google_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "provider-google-key",
		APIFormat: "gemini",
		Models:    []string{allowed, outside},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	actions := []string{"generateContent", "streamGenerateContent", "embedContent", "countTokens"}
	for _, tc := range []struct {
		name      string
		model     string
		wantAllow bool
		wantPath  string
	}{
		{"outside model", outside, false, ""},
		{"alias to outside model", "outside-alias", false, ""},
		{"inside model", allowed, true, "/v1beta/models/" + allowed + ":"},
		{"alias to inside model", "inside-alias", true, "/v1beta/models/" + allowed + ":"},
	} {
		for _, action := range actions {
			t.Run(tc.name+"/"+action, func(t *testing.T) {
				mu.Lock()
				upstreamPaths = nil
				mu.Unlock()

				req := httptest.NewRequest(http.MethodPost,
					"/v1beta/models/"+tc.model+":"+action,
					bytes.NewBufferString(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+callerKey)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)

				mu.Lock()
				defer mu.Unlock()
				if !tc.wantAllow {
					if w.Code != http.StatusForbidden {
						t.Fatalf("status=%d, want 403; body=%s", w.Code, w.Body.String())
					}
					if !strings.Contains(w.Body.String(), "is not available for this API key") {
						t.Errorf("unexpected denial body: %s", w.Body.String())
					}
					if len(upstreamPaths) != 0 {
						t.Errorf("denied request reached the upstream: %v", upstreamPaths)
					}
					return
				}
				if w.Code != http.StatusOK {
					t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
				}
				if len(upstreamPaths) != 1 || upstreamPaths[0] != tc.wantPath+action {
					t.Errorf("upstream paths = %v, want [%s]", upstreamPaths, tc.wantPath+action)
				}
			})
		}
	}
}
