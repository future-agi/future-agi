package server

import (
	"bytes"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A model fallback taken on the native GenAI route because no provider serves
// the requested model is held to the key's access groups, as on chat, whether
// the chain is the gateway's or the key's org's: one outside them is skipped,
// and with none left the caller gets the requested model's own failure. A key
// with no groups is not restricted.
func TestGenAINativeModelFallbackRespectsAccessGroups(t *testing.T) {
	// No provider lists onlyOutside or outsideFirst, so each is served only
	// through its fallback chain.
	const (
		groupedKey   = "sk-agentcc-genai-fallback-grouped"
		ungroupedKey = "sk-agentcc-genai-fallback-open"
		onlyOutside  = "gemini-3.8-ultra"
		outsideFirst = "gemini-3.8-max"
		inside       = "gemini-3.8-flash"
		outside      = "gemini-3.8-pro"
		org          = "genai-fallback-org"
	)
	chains := map[string][]string{
		onlyOutside:  {outside},
		outsideFirst: {outside, inside},
	}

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

	actions := []string{"generateContent", "streamGenerateContent", "embedContent", "countTokens"}
	for _, orgChains := range []bool{false, true} {
		t.Run(fmt.Sprintf("org_chains=%t", orgChains), func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			// The org's chains are used in place of the gateway's, so in that
			// variant the gateway has none: a fallback served there came from
			// the org's chain.
			groupedMeta := map[string]string{"access_groups": "g1"}
			var openMeta map[string]string
			var tenants *tenant.Store
			if orgChains {
				groupedMeta["org_id"] = org
				openMeta = map[string]string{"org_id": org}
				tenants = tenant.NewStore()
				tenants.Set(org, &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelFallbacks: chains}})
			} else {
				cfg.Routing.ModelFallbacks = chains
			}
			// Neither key has its own model or provider list, so only the
			// groups can refuse a fallback.
			cfg.Auth.Keys = []config.AuthKeyConfig{
				{
					Name:     "genai-fallback-grouped",
					Key:      groupedKey,
					Owner:    "test-org",
					KeyType:  "internal",
					Metadata: groupedMeta,
				},
				{
					Name:     "genai-fallback-open",
					Key:      ungroupedKey,
					Owner:    "test-org",
					KeyType:  "internal",
					Metadata: openMeta,
				},
			}
			cfg.Routing.AccessGroups = config.AccessGroupsConfig{
				"g1": {Models: []string{onlyOutside, outsideFirst, inside}},
			}
			// Two providers, so a model neither lists resolves to none of them
			// rather than to the only one, and the fallback chain is walked.
			cfg.Providers["google_inside"] = config.ProviderConfig{
				BaseURL:   upstream.URL,
				APIKey:    "provider-google-key",
				APIFormat: "gemini",
				Models:    []string{inside},
			}
			cfg.Providers["google_outside"] = config.ProviderConfig{
				BaseURL:   upstream.URL,
				APIKey:    "provider-google-key",
				APIFormat: "gemini",
				Models:    []string{outside},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			t.Cleanup(func() { registry.Close() })
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenants, nil)
			srv.ready.Store(true)

			// served is the fallback the upstream is sent, or "" when the
			// request is refused.
			for _, tc := range []struct {
				name   string
				key    string
				model  string
				served string
			}{
				{"grouped key, only fallback outside its groups", groupedKey, onlyOutside, ""},
				{"grouped key, fallback outside then inside its groups", groupedKey, outsideFirst, inside},
				{"key with no groups", ungroupedKey, onlyOutside, outside},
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
						req.Header.Set("Authorization", "Bearer "+tc.key)
						w := httptest.NewRecorder()
						srv.httpServer.Handler.ServeHTTP(w, req)

						mu.Lock()
						defer mu.Unlock()
						body := w.Body.String()
						if tc.served == "" {
							// The requested model's own failure, as with no
							// fallback configured, and nothing about the
							// fallback.
							if w.Code != http.StatusNotFound {
								t.Fatalf("status=%d, want 404; body=%s", w.Code, body)
							}
							if !strings.Contains(body, "NOT_FOUND") || !strings.Contains(body, tc.model) {
								t.Errorf("unexpected refusal body: %s", body)
							}
							if strings.Contains(body, outside) {
								t.Errorf("refusal names the fallback model: %s", body)
							}
							if len(upstreamPaths) != 0 {
								t.Errorf("refused fallback reached the upstream: %v", upstreamPaths)
							}
							return
						}
						if w.Code != http.StatusOK {
							t.Fatalf("status=%d body=%s", w.Code, body)
						}
						want := "/v1beta/models/" + tc.served + ":" + action
						if len(upstreamPaths) != 1 || upstreamPaths[0] != want {
							t.Errorf("upstream paths = %v, want [%s]", upstreamPaths, want)
						}
					})
				}
			}
		})
	}
}
