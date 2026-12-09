package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pcae"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/rotation"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestP0_1_ProductionConnectorProxyRouteEnforcesPCAEGate(t *testing.T) {
	secret := "prod-route-pcae-hmac-secret-32by"
	s, _, _, _ := proxyRouteFixture(t)
	s.cfg = &config.Config{
		Security: config.SecurityConfig{
			PCAE: config.PCAEConfig{
				Enabled: true,
				Keys: []config.PCAEKeyConfig{
					{
						KeyID:      "prod-k1",
						Algorithm:  string(pcae.AlgHMACSHA256),
						HMACSecret: secret,
					},
				},
			},
		},
	}

	// Allow POST on catalog fixture so the request reaches PCAE enforcement.
	cat := &manifest.Catalog{
		Apps: []*manifest.App{{
			ID: "vendor",
			Providers: []*manifest.Provider{{
				ID:      "remote",
				Version: "1.0.0",
				XGateway: &manifest.ProviderXGateway{
					Proxy: &manifest.Proxy{
						BaseURL:        "https://api.vendor.example",
						AllowedMethods: []string{"GET", "POST"},
					},
				},
			}},
		}},
	}

	router := NewRouter()
	router.Handle("POST", "/v1/connectors/{serverId}/proxy", s.connectorProxyHandler(cat))

	// 1. POST /wires without PCAE cert -> blocked 403 fail-closed (even if client spoofs X-Omega-Effect-Class: pure!).
	body := `{"method":"POST","path":"/wires","body":{"amount":500}}`
	reqNoCert := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(body))
	reqNoCert.Header.Set("Authorization", "Bearer user-a")
	reqNoCert.Header.Set("X-User-Id", "user-a")
	reqNoCert.Header.Set(pcae.HeaderEffectClass, "pure") // Attempt client downgrade!
	wNoCert := httptest.NewRecorder()
	router.ServeHTTP(wNoCert, reqNoCert)
	if wNoCert.Code != http.StatusForbidden {
		t.Fatalf("P0-1 prod route bypass: uncertified POST /wires with spoofed 'pure' header got status=%d body=%s, want 403",
			wNoCert.Code, wNoCert.Body.String())
	}

	// 2. Valid PCAE certificate signed for authenticated principal org-a passes PCAE verification
	// (fails later at fake vendor DNS/connect -> 502, proving PCAE accepted and set X-Omega-PCAE-Verified: true),
	// AND replaying the exact same cert on the next request returns 403 pcae_nonce_replayed
	// (proving the PCAE gate & anti-replay cache persist across requests!).
	now := time.Now()
	rootSum := sha256.Sum256([]byte("prod-state-root"))
	cert := &pcae.ProofCertificate{
		CertificateID:    "prod-cert-1",
		TenantID:         "org-a",
		ToolName:         "mine:POST:/wires",
		EffectClass:      pcae.EffectIrreversible,
		ActionDigest:     pcae.ComputeActionDigest("mine", "POST", "/wires", nil, []byte(`{"amount":500}`)),
		StateRootHash:    hex.EncodeToString(rootSum[:]),
		InvariantsPassed: []string{"ok"},
		Nonce:            1,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(2 * time.Minute).UnixMilli(),
		KeyID:            "prod-k1",
	}
	if err := pcae.SignHMAC(cert, []byte(secret)); err != nil {
		t.Fatalf("SignHMAC: %v", err)
	}
	encoded, err := pcae.EncodeCertificateHeader(cert)
	if err != nil {
		t.Fatalf("EncodeCertificateHeader: %v", err)
	}

	reqValid := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(body))
	reqValid.Header.Set("Authorization", "Bearer user-a")
	reqValid.Header.Set("X-User-Id", "user-a")
	reqValid.Header.Set(pcae.HeaderCertificate, encoded)
	wValid := httptest.NewRecorder()
	router.ServeHTTP(wValid, reqValid)
	if wValid.Code == http.StatusForbidden || wValid.Header().Get(pcae.HeaderVerified) != "true" {
		t.Fatalf("valid prod PCAE cert should pass gate: status=%d verified=%q body=%s",
			wValid.Code, wValid.Header().Get(pcae.HeaderVerified), wValid.Body.String())
	}

	reqReplay := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(body))
	reqReplay.Header.Set("Authorization", "Bearer user-a")
	reqReplay.Header.Set("X-User-Id", "user-a")
	reqReplay.Header.Set(pcae.HeaderCertificate, encoded)
	wReplay := httptest.NewRecorder()
	router.ServeHTTP(wReplay, reqReplay)
	if wReplay.Code != http.StatusForbidden || !strings.Contains(wReplay.Body.String(), "pcae_nonce_replayed") {
		t.Fatalf("P0-1 prod route replay failed to block: status=%d body=%s", wReplay.Code, wReplay.Body.String())
	}
}

func TestP1_5_PromptCacheMetadataKeysReservedAndStripped(t *testing.T) {
	for _, key := range []string{metaPromptCacheKey, metaPromptCacheAffinity, "prompt_cache_custom"} {
		if !isBlockedMetadataKey(key) {
			t.Fatalf("P1-5 regression: metadata key %q must be reserved", key)
		}
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	raw := json.RawMessage(`{"prompt_cache_key":"` + strings.Repeat("A", 10000) + `","prompt_cache_affinity_provider":"spoofed-provider","user_tag":"safe"}`)
	mergeCallerMetadata(rc, raw)
	if _, ok := rc.Metadata[metaPromptCacheKey]; ok {
		t.Fatalf("P1-5 regression: caller metadata %q was not stripped", metaPromptCacheKey)
	}
	if _, ok := rc.Metadata[metaPromptCacheAffinity]; ok {
		t.Fatalf("P1-5 regression: caller metadata %q was not stripped", metaPromptCacheAffinity)
	}
	if rc.Metadata["user_tag"] != "safe" {
		t.Fatalf("non-reserved caller metadata should be preserved")
	}
}

func TestP1_7_AllBoundedAdminAndScheduledEndpointsRejectOversizedBodiesWith413(t *testing.T) {
	adminKey := "test-admin-secret-key"
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	keyHandlers := NewKeyHandlers(ks, adminKey)
	orgHandlers := NewOrgConfigHandlers(tenant.NewStore(), adminKey, nil)
	rotHandlers := NewRotationHandlers(rotation.NewManager(time.Minute, func(_, _ string) {}), adminKey)

	makeBigJSON := func(size int) string {
		return `{"pad":"` + strings.Repeat("A", size) + `"}`
	}

	cases := []struct {
		name    string
		method  string
		path    string
		size    int
		handler http.HandlerFunc
	}{
		{"POST /-/keys", http.MethodPost, "/-/keys", maxAdminKeyBodyBytes + 1024, keyHandlers.CreateKey},
		{"PUT /-/keys/{key_id}", http.MethodPut, "/-/keys/k1?key_id=k1", maxAdminKeyBodyBytes + 1024, keyHandlers.UpdateKey},
		{"POST /-/keys/{key_id}/credits", http.MethodPost, "/-/keys/k1/credits?key_id=k1", maxAdminSmallBodyBytes + 1024, keyHandlers.AddCredits},
		{"PUT /-/orgs/{org_id}/config", http.MethodPut, "/-/orgs/org-1/config?org_id=org-1", maxAdminOrgBodyBytes + 1024, orgHandlers.SetOrgConfig},
		{"POST /-/orgs/configs/bulk", http.MethodPost, "/-/orgs/configs/bulk", maxAdminBulkBodyBytes + 1024, orgHandlers.BulkLoadOrgConfigs},
		{"POST /-/admin/providers/{id}/rotate", http.MethodPost, "/-/admin/providers/p1/rotate?id=p1", maxAdminSmallBodyBytes + 1024, rotHandlers.StartRotation},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(makeBigJSON(tc.size)))
			req.Header.Set("Authorization", "Bearer "+adminKey)
			w := httptest.NewRecorder()
			tc.handler(w, req)
			if w.Code != http.StatusRequestEntityTooLarge {
				t.Fatalf("P1-7 unbounded body: %s returned status=%d want 413 (body=%s)", tc.name, w.Code, w.Body.String())
			}
		})
	}
}

func TestP1_7_ChatRequestSinglePassAndNestingDepthCap(t *testing.T) {
	// 1. Deeply nested JSON (> 256 levels) rejected before allocation amplification.
	deep := strings.Repeat(`{"a":`, 500) + `1` + strings.Repeat(`}`, 500)
	var reqDeep models.ChatCompletionRequest
	err := json.Unmarshal([]byte(deep), &reqDeep)
	if !errors.Is(err, models.ErrJSONTooDeep) {
		t.Fatalf("P1-7 regression: deeply nested JSON got err=%v, want ErrJSONTooDeep", err)
	}

	// 2. Single-pass decode preserves both known typed fields and unknown Extra fields.
	valid := `{"model":"gpt-5","n":3,"max_tokens":512,"messages":[{"role":"user","content":"hi"}],"prompt_cache_key":"sess-1","custom_ext":{"k":"v"}}`
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(valid), &req); err != nil {
		t.Fatalf("valid ChatCompletionRequest UnmarshalJSON failed: %v", err)
	}
	if req.Model != "gpt-5" || req.N == nil || *req.N != 3 || req.MaxTokens == nil || *req.MaxTokens != 512 || len(req.Messages) != 1 {
		t.Fatalf("typed fields mismatch: %+v", req)
	}
	if string(req.Extra["prompt_cache_key"]) != `"sess-1"` || string(req.Extra["custom_ext"]) != `{"k":"v"}` {
		t.Fatalf("extra fields mismatch: %+v", req.Extra)
	}
}

type tcpRSTFlushingWriter struct {
	header      http.Header
	writes      int
	failOnWrite int
}

func (w *tcpRSTFlushingWriter) Header() http.Header         { return w.header }
func (w *tcpRSTFlushingWriter) WriteHeader(int)             {}
func (w *tcpRSTFlushingWriter) Flush()                      {}
func (w *tcpRSTFlushingWriter) Write(p []byte) (int, error) {
	w.writes++
	if w.writes >= w.failOnWrite {
		return 0, errors.New("connection reset by peer")
	}
	return len(p), nil
}

type rstStreamProvider struct {
	cancelled chan struct{}
	exited    chan struct{}
}

func (p *rstStreamProvider) ID() string { return "rst-prov" }
func (p *rstStreamProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, errors.New("unused")
}
func (p *rstStreamProvider) ListModels(context.Context) ([]models.ModelObject, error) { return nil, nil }
func (p *rstStreamProvider) Close() error                                             { return nil }
func (p *rstStreamProvider) StreamChatCompletion(ctx context.Context, _ *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 4)
	errs := make(chan error, 1)
	go func() {
		defer close(p.exited)
		defer close(chunks)
		defer close(errs)
		for i := 0; i < 200; i++ {
			txt := "tok"
			ch := models.StreamChunk{
				ID:      "chatcmpl-rst",
				Model:   "gpt-test",
				Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: &txt}}},
			}
			select {
			case chunks <- ch:
			case <-ctx.Done():
				close(p.cancelled)
				return
			}
		}
	}()
	return chunks, errs
}

type detachedPostPlugin struct {
	postCtxAlive atomic.Bool
	postCalled   atomic.Bool
}

func (p *detachedPostPlugin) Name() string  { return "detached-check" }
func (p *detachedPostPlugin) Priority() int { return 500 }
func (p *detachedPostPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *detachedPostPlugin) ProcessResponse(ctx context.Context, _ *models.RequestContext) pipeline.PluginResult {
	p.postCalled.Store(true)
	if ctx.Err() == nil {
		p.postCtxAlive.Store(true)
	}
	return pipeline.ResultContinue()
}

func TestP1_3_ChatStreamWriteErrorCancelsDrainsAndDetachesFinalize(t *testing.T) {
	prov := &rstStreamProvider{
		cancelled: make(chan struct{}),
		exited:    make(chan struct{}),
	}
	postPlug := &detachedPostPlugin{}
	engine := pipeline.NewEngine(postPlug)
	reg, err := providers.NewRegistry(&config.Config{})
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}

	h := NewHandlers(
		reg,
		engine,
		1<<20,
		5*time.Second,
		5*time.Second,
		nil, nil, nil, nil, nil, nil, nil, nil,
		config.StreamingGuardrailConfig{},
		nil, nil, nil, nil,
	)

	// Simulate an already-failing TCP connection on the 2nd SSE write.
	w := &tcpRSTFlushingWriter{header: make(http.Header), failOnWrite: 2}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "req-rst-1"
	rc.Model = "gpt-test"
	rc.IsStream = true
	rc.Request = &models.ChatCompletionRequest{
		Model:    "gpt-test",
		Stream:   true,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}

	// Cancel client context on write failure simulation.
	reqCtx, reqCancel := context.WithCancel(context.Background())
	defer reqCancel()

	h.handleStream(reqCtx, w, rc, prov, nil)

	select {
	case <-prov.exited:
	case <-time.After(3 * time.Second):
		t.Fatal("P1-3 regression: provider stream goroutine leaked after client SSE write error")
	}
	if !postPlug.postCalled.Load() || !postPlug.postCtxAlive.Load() {
		t.Fatalf("P1-3 regression: post-plugins did not run with detached live context (called=%v alive=%v)",
			postPlug.postCalled.Load(), postPlug.postCtxAlive.Load())
	}
}
