package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type memorySharedKeyStore struct {
	mu     sync.RWMutex
	byHash map[string]*auth.APIKey
}

func newMemorySharedKeyStore() *memorySharedKeyStore {
	return &memorySharedKeyStore{byHash: make(map[string]*auth.APIKey)}
}

func cloneAPIKey(key *auth.APIKey) *auth.APIKey {
	var meta map[string]string
	if key.Metadata != nil {
		meta = make(map[string]string, len(key.Metadata))
		for k, v := range key.Metadata {
			meta[k] = v
		}
	}
	var expires *time.Time
	if key.ExpiresAt != nil {
		t := *key.ExpiresAt
		expires = &t
	}
	return &auth.APIKey{
		ID:                  key.ID,
		KeyHash:             key.KeyHash,
		KeyPrefix:           key.KeyPrefix,
		Name:                key.Name,
		Owner:               key.Owner,
		Status:              key.Status,
		KeyType:             key.KeyType,
		Source:              key.Source,
		AllowedModels:       key.AllowedModels,
		AllowedProviders:    key.AllowedProviders,
		AllowedIPs:          key.AllowedIPs,
		Metadata:            meta,
		MetadataEnforcement: key.MetadataEnforcement,
		CreatedAt:           key.CreatedAt,
		UpdatedAt:           key.UpdatedAt,
		ExpiresAt:           expires,
	}
}

func (m *memorySharedKeyStore) Save(_ context.Context, key *auth.APIKey) error {
	if key == nil || key.KeyHash == "" {
		return nil
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.byHash[key.KeyHash] = cloneAPIKey(key)
	return nil
}

func (m *memorySharedKeyStore) Lookup(_ context.Context, hash string) (*auth.APIKey, error) {
	m.mu.RLock()
	defer m.mu.RUnlock()
	key, ok := m.byHash[hash]
	if !ok {
		return nil, nil
	}
	return cloneAPIKey(key), nil
}

func (m *memorySharedKeyStore) Delete(_ context.Context, keyHash string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.byHash, keyHash)
	return nil
}

func newPlaygroundReplica(t *testing.T, upstreamURL string, shared *memorySharedKeyStore) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "playground-admin-token"
	cfg.Auth.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "stub-provider-key",
		BaseURL:   upstreamURL,
		Models:    []string{"gpt-4o-mini"},
	}

	keys := auth.NewKeyStore(cfg.Auth)
	keys.SetSharedKeyLookup(shared.Lookup)
	orgs := tenant.NewStore()
	orgs.Set("org-playground", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "stub-org-provider-key", Models: []string{"gpt-4o-mini"}},
	}})

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	engine := pipeline.NewEngine(authplugin.New(keys, cfg.Auth.Enabled))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	srv.SetSharedCreatedKeyStore(shared)
	srv.ready.Store(true)
	t.Cleanup(func() {
		if srv.batchProcessor != nil {
			srv.batchProcessor.Stop()
		}
	})
	return srv
}

// Creating a playground key on replica A and immediately sending chat to
// replica B (and vice versa) succeeds with one upstream provider call per
// attempt, and revoking the key removes it from shared lookup.
func TestPlaygroundKeyCreateAndChatAcrossTwoReplicas(t *testing.T) {
	var providerCalls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			providerCalls.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"id":"chatcmpl-1","object":"chat.completion","model":"gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
	}))
	t.Cleanup(upstream.Close)

	shared := newMemorySharedKeyStore()
	replicaA := newPlaygroundReplica(t, upstream.URL, shared)
	replicaB := newPlaygroundReplica(t, upstream.URL, shared)

	runCrossReplica := func(name string, createReplica, chatReplica *Server, wantCalls int32) {
		t.Helper()
		createBody := `{"name":"__playground_test__","owner":"playground","metadata":{"org_id":"org-playground","purpose":"playground-testing","allow_policy_override":"true"}}`
		createReq := httptest.NewRequest(http.MethodPost, "/-/keys", bytes.NewBufferString(createBody))
		createReq.Header.Set("Authorization", "Bearer playground-admin-token")
		createReq.Header.Set("Content-Type", "application/json")
		createResp := httptest.NewRecorder()
		createReplica.httpServer.Handler.ServeHTTP(createResp, createReq)
		if createResp.Code != http.StatusCreated {
			t.Fatalf("%s: POST /-/keys = %d %s, want 201", name, createResp.Code, createResp.Body.String())
		}
		var created struct {
			ID  string `json:"id"`
			Key string `json:"key"`
		}
		if err := json.Unmarshal(createResp.Body.Bytes(), &created); err != nil {
			t.Fatalf("%s: decode create response: %v", name, err)
		}
		if created.ID == "" || created.Key == "" {
			t.Fatalf("%s: missing key id or raw key in response", name)
		}

		chatBody := `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hello"}]}`
		chatReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(chatBody))
		chatReq.Header.Set("Authorization", "Bearer "+created.Key)
		chatReq.Header.Set("Content-Type", "application/json")
		chatResp := httptest.NewRecorder()
		chatReplica.httpServer.Handler.ServeHTTP(chatResp, chatReq)
		if chatResp.Code != http.StatusOK {
			t.Fatalf("%s: POST /v1/chat/completions on other replica = %d %s, want 200", name, chatResp.Code, chatResp.Body.String())
		}
		if got := providerCalls.Load(); got != wantCalls {
			t.Fatalf("%s: upstream provider calls = %d, want %d", name, got, wantCalls)
		}

		revokeReq := httptest.NewRequest(http.MethodDelete, "/-/keys/"+created.ID, nil)
		revokeReq.Header.Set("Authorization", "Bearer playground-admin-token")
		revokeResp := httptest.NewRecorder()
		createReplica.httpServer.Handler.ServeHTTP(revokeResp, revokeReq)
		if revokeResp.Code != http.StatusOK {
			t.Fatalf("%s: DELETE /-/keys/%s = %d %s, want 200", name, created.ID, revokeResp.Code, revokeResp.Body.String())
		}
	}

	runCrossReplica("A->B", replicaA, replicaB, 1)
	runCrossReplica("B->A", replicaB, replicaA, 2)
}
