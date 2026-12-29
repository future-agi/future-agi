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
			Models: []string{allowed},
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

// A provider prefix that chooses no provider falls back to the only one, which
// gets the bare model: the key's groups must allow that model, not just the
// prefixed name a wildcard happens to match.
func TestGenAINativeChecksTheModelAQualifiedNameSends(t *testing.T) {
	const (
		groupedKey   = "sk-agentcc-genai-qualified-grouped"
		ungroupedKey = "sk-agentcc-genai-qualified-open"
		allowed      = "gemini-3.8-flash"
		outside      = "gemini-3.8-pro"
		fakePrefix   = "gemini-3.8-flash-x"
		slashed      = "team/gemini-3.8-pro"
	)

	var mu sync.Mutex
	upstreamCalls := 0
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost { // Startup connectivity probe.
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		mu.Lock()
		upstreamCalls++
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"candidates":[],"totalTokens":1}`))
	}))
	defer upstream.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "genai-qualified-grouped",
			Key:      groupedKey,
			Owner:    "test-org",
			KeyType:  "internal",
			Metadata: map[string]string{"access_groups": "g1"},
		},
		{
			Name:    "genai-qualified-open",
			Key:     ungroupedKey,
			Owner:   "test-org",
			KeyType: "internal",
		},
	}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"g1": {Models: []string{
			allowed + "*",
			"google_fixture/" + allowed + "*",
			"google_fixture/" + outside,
			"google_fixture/" + slashed,
			"vertex_ai/" + outside,
		}},
	}
	cfg.Providers["google_fixture"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "provider-google-key",
		APIFormat: "gemini",
		// A qualified name listed as it is, under a provider of another id.
		Models: []string{allowed, outside, "vertex_ai/" + outside, slashed, allowed + "/listed"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	forgedConfigured := `{"model_map_matched":"` + fakePrefix + "/" + outside +
		`","org_provider_model_match":"` + fakePrefix + "/" + outside + `"}`
	for _, tc := range []struct {
		name      string
		path      string
		key       string
		meta      string
		wantAllow bool
	}{
		{"wildcard-matching prefix in the path", "/v1beta/models/" + fakePrefix + "/" + outside + ":generateContent", groupedKey, "", false},
		{"wildcard-matching prefix in the path, countTokens", "/v1beta/models/" + fakePrefix + "/" + outside + ":countTokens", groupedKey, "", false},
		{"wildcard-matching ?provider=", "/v1beta/models/" + outside + ":generateContent?provider=" + fakePrefix, groupedKey, "", false},
		{"caller metadata claiming the name is configured", "/v1beta/models/" + fakePrefix + "/" + outside + ":generateContent", groupedKey, forgedConfigured, false},
		{"a '/' inside ?provider=", "/v1beta/models/" + outside + ":generateContent?provider=" + fakePrefix + "/" + allowed + "-y", groupedKey, "", false},
		{"the provider then a '/' inside ?provider=", "/v1beta/models/" + outside + ":generateContent?provider=google_fixture/" + allowed + "-y", groupedKey, "", false},
		{"a prefix that chose no provider, before a model inside", "/v1beta/models/" + fakePrefix + "/" + allowed + ":generateContent", groupedKey, "", false},
		{"the resolved provider as prefix", "/v1beta/models/google_fixture/" + outside + ":generateContent", groupedKey, "", true},
		{"a qualified name a provider lists", "/v1beta/models/vertex_ai/" + outside + ":generateContent", groupedKey, "", true},
		{"a model inside the wildcard", "/v1beta/models/" + allowed + ":generateContent", groupedKey, "", true},
		{"the provider before a model with a '/' that it lists", "/v1beta/models/google_fixture/" + slashed + ":generateContent", groupedKey, "", true},
		{"the same, countTokens", "/v1beta/models/google_fixture/" + slashed + ":countTokens", groupedKey, "", true},
		{"the same with escaped slashes", "/v1beta/models/google_fixture%2Fteam%2F" + outside + ":generateContent", groupedKey, "", true},
		{"a model with a '/' inside the wildcard, listed", "/v1beta/models/google_fixture/" + allowed + "/listed:generateContent", groupedKey, "", true},
		{"a prefix that chose no provider, before a model with a '/'", "/v1beta/models/" + fakePrefix + "/" + slashed + ":generateContent", groupedKey, "", false},
		{"a listed model with a '/' outside the groups", "/v1beta/models/google_fixture/vertex_ai/" + outside + ":generateContent", groupedKey, "", false},
		{"a key with no groups, a model with a '/'", "/v1beta/models/google_fixture/" + slashed + ":generateContent", ungroupedKey, "", true},
		{"a key with no groups", "/v1beta/models/" + fakePrefix + "/" + outside + ":generateContent", ungroupedKey, "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mu.Lock()
			upstreamCalls = 0
			mu.Unlock()

			req := httptest.NewRequest(http.MethodPost, tc.path,
				bytes.NewBufferString(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+tc.key)
			if tc.meta != "" {
				req.Header.Set("x-agentcc-metadata", tc.meta)
			}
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
				if upstreamCalls != 0 {
					t.Errorf("denied request reached the upstream %d times", upstreamCalls)
				}
				return
			}
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}
			if upstreamCalls != 1 {
				t.Errorf("upstream calls = %d, want 1", upstreamCalls)
			}
		})
	}
}
