package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestPlatformByokHeader_AuthorizedAndMetadataAndNoLeak(t *testing.T) {
	const (
		orgA        = "org-pbyok-a"
		orgB        = "org-pbyok-b"
		platKeyA    = "sk-agentcc-plat-orga-0123456789abcdef"
		userKeyA    = "sk-agentcc-user-orga-0123456789abcdef"
		platKeyB    = "sk-agentcc-plat-orgb-0123456789abcdef"
		settingsKey = "sk-settings-secret-998877665544332211"
	)

	var (
		mu                sync.Mutex
		gotAuth           string
		gotProviderKeyHdr string
		upstreamCalls     int
	)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if r.Method == http.MethodPost {
			mu.Lock()
			upstreamCalls++
			gotAuth = r.Header.Get("Authorization")
			gotProviderKeyHdr = r.Header.Get(models.ProviderKeyHeader)
			mu.Unlock()
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-1","object":"chat.completion","model":"gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}`))
	}))
	defer upstream.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "plat-a",
			Key:     platKeyA,
			Owner:   "platform",
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":             orgA,
				"auth_platform_byok": "true",
			},
		},
		{
			Name:    "user-a",
			Key:     userKeyA,
			Owner:   "user-a",
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id": orgA,
			},
		},
		{
			Name:    "plat-b",
			Key:     platKeyB,
			Owner:   "platform",
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":             orgB,
				"auth_platform_byok": "true",
			},
		},
	}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "sk-operator-never-use",
		APIFormat:    "openai",
		Models:       []string{"gpt-4o-mini"},
		AutoDiscover: &off,
	}
	cfg.Security.InternalListenAddr = "127.0.0.1:0"
	cfg.Logging.RequestLogging.Enabled = true
	cfg.Logging.RequestLogging.IncludeBodies = true

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })

	tenants := tenant.NewStore()
	tenants.Set(orgA, &tenant.OrgConfig{
		Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"keyword-blocklist": {
					Enabled: true,
					Action:  "block",
					Config: map[string]any{
						"patterns": []any{"FORBIDDEN_MARKER_42"},
					},
				},
			},
		},
	})
	tenants.Set(orgB, &tenant.OrgConfig{})

	keyStore := auth.NewKeyStore(cfg.Auth)
	grRegistry := map[string]guardrails.Guardrail{
		"keyword-blocklist": blocklist.New(map[string]any{}),
	}
	grFactory := func(name string, checkCfg map[string]any) guardrails.Guardrail {
		if name == "keyword-blocklist" {
			return blocklist.New(checkCfg)
		}
		return nil
	}
	grEngine := guardrails.NewEngine(cfg.Guardrails, grRegistry)
	grPlugin := guardrails.NewPlugin(grEngine, grRegistry, grFactory, nil, tenants)
	logPlugin := logging.New(cfg.Logging.RequestLogging, tenants)
	eng := pipeline.NewEngine(authplugin.New(keyStore, true), grPlugin, logPlugin)
	srv := New(cfg, "", registry, eng, keyStore, grEngine, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	body := `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hello"}]}`

	// 1. Public listener refuses X-Agentcc-Provider-Key when InternalListenAddr is configured.
	reqPub := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	reqPub.Header.Set("Content-Type", "application/json")
	reqPub.Header.Set("Authorization", "Bearer "+platKeyA)
	reqPub.Header.Set("X-Org-Id", orgA)
	reqPub.Header.Set(models.ProviderKeyHeader, settingsKey)
	reqPub.Header.Set("X-Agentcc-Provider", "openai")
	rrPub := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rrPub, reqPub)
	if rrPub.Code != http.StatusBadRequest {
		t.Fatalf("public listener status = %d, want 400; body=%s", rrPub.Code, rrPub.Body.String())
	}
	if !strings.Contains(rrPub.Body.String(), models.CodeProviderKeyHeaderNotAllowed) {
		t.Fatalf("expected %s, got %s", models.CodeProviderKeyHeaderNotAllowed, rrPub.Body.String())
	}
	if strings.Contains(rrPub.Body.String(), settingsKey) {
		t.Fatalf("provider key leaked in public refusal body")
	}

	// 2. Normal user key on internal listener is refused.
	reqUser := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	reqUser.Header.Set("Content-Type", "application/json")
	reqUser.Header.Set("Authorization", "Bearer "+userKeyA)
	reqUser.Header.Set("X-Org-Id", orgA)
	reqUser.Header.Set(models.ProviderKeyHeader, settingsKey)
	rrUser := httptest.NewRecorder()
	srv.internalServer.Handler.ServeHTTP(rrUser, reqUser)
	if rrUser.Code != http.StatusBadRequest {
		t.Fatalf("user key status = %d, want 400; body=%s", rrUser.Code, rrUser.Body.String())
	}
	if !strings.Contains(rrUser.Body.String(), models.CodeProviderKeyHeaderNotAllowed) {
		t.Fatalf("expected %s for user key, got %s", models.CodeProviderKeyHeaderNotAllowed, rrUser.Body.String())
	}

	// 3. Cross-org X-Org-Id with org-a platform key answers 403 org_mismatch.
	reqCross := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	reqCross.Header.Set("Content-Type", "application/json")
	reqCross.Header.Set("Authorization", "Bearer "+platKeyA)
	reqCross.Header.Set("X-Org-Id", orgB)
	reqCross.Header.Set(models.ProviderKeyHeader, settingsKey)
	rrCross := httptest.NewRecorder()
	srv.internalServer.Handler.ServeHTTP(rrCross, reqCross)
	if rrCross.Code != http.StatusForbidden {
		t.Fatalf("cross-org status = %d, want 403; body=%s", rrCross.Code, rrCross.Body.String())
	}
	if !strings.Contains(rrCross.Body.String(), middleware.CodeOrgMismatch) {
		t.Fatalf("expected %s, got %s", middleware.CodeOrgMismatch, rrCross.Body.String())
	}

	// 4. Org-a platform key on internal listener succeeds using settingsKey (never operator key).
	reqOK := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	reqOK.Header.Set("Content-Type", "application/json")
	reqOK.Header.Set("Authorization", "Bearer "+platKeyA)
	reqOK.Header.Set("X-Org-Id", orgA)
	reqOK.Header.Set(models.ProviderKeyHeader, settingsKey)
	reqOK.Header.Set("X-Agentcc-Provider", "openai")
	reqOK.Header.Set("X-Fi-Source", "run_prompt")
	reqOK.Header.Set("Run-Type", "dataset_column")
	reqOK.Header.Set("Template-Id", "tpl-123")
	reqOK.Header.Set("Dataset-Id", "ds-456")
	reqOK.Header.Set("Run-Id", "run-789")
	reqOK.Header.Set("Workspace-Id", "ws-321")
	rrOK := httptest.NewRecorder()
	srv.internalServer.Handler.ServeHTTP(rrOK, reqOK)
	if rrOK.Code != http.StatusOK {
		t.Fatalf("authorized platform key status = %d, want 200; body=%s", rrOK.Code, rrOK.Body.String())
	}
	mu.Lock()
	calls, authSeen, hdrSeen := upstreamCalls, gotAuth, gotProviderKeyHdr
	mu.Unlock()
	if calls != 1 {
		t.Fatalf("upstream calls = %d, want 1", calls)
	}
	if authSeen != "Bearer "+settingsKey {
		t.Fatalf("upstream Authorization = %q, want Bearer <settingsKey>", authSeen)
	}
	if hdrSeen != "" {
		t.Fatalf("upstream received %s header", models.ProviderKeyHeader)
	}

	// 5. Org deny-regex guardrail refuses marked row with 403 guardrail_error before upstream.
	blockedBody := `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"please run FORBIDDEN_MARKER_42 now"}]}`
	reqBlock := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(blockedBody))
	reqBlock.Header.Set("Content-Type", "application/json")
	reqBlock.Header.Set("Authorization", "Bearer "+platKeyA)
	reqBlock.Header.Set("X-Org-Id", orgA)
	reqBlock.Header.Set(models.ProviderKeyHeader, settingsKey)
	reqBlock.Header.Set("X-Agentcc-Provider", "openai")
	rrBlock := httptest.NewRecorder()
	srv.internalServer.Handler.ServeHTTP(rrBlock, reqBlock)
	if rrBlock.Code != http.StatusForbidden {
		t.Fatalf("guardrail block status = %d, want 403; body=%s", rrBlock.Code, rrBlock.Body.String())
	}
	var errResp struct {
		Error struct {
			Type string `json:"type"`
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(rrBlock.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("unmarshal guardrail error: %v", err)
	}
	if errResp.Error.Type != models.ErrTypeGuardrail {
		t.Fatalf("guardrail error type = %q, want %q", errResp.Error.Type, models.ErrTypeGuardrail)
	}
	mu.Lock()
	callsAfterBlock := upstreamCalls
	mu.Unlock()
	if callsAfterBlock != 1 {
		t.Fatalf("guardrail-blocked request reached upstream (calls=%d)", callsAfterBlock)
	}
}

func TestApplyPlatformMetadataHeaders(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	req.Header.Set("X-Fi-Source", "experiment")
	req.Header.Set("Run-Type", "prompt_column")
	req.Header.Set("Template-Id", "tpl-1")
	req.Header.Set("Dataset-Id", "ds-2")
	req.Header.Set("Run-Id", "run-3")
	req.Header.Set("Workspace-Id", "ws-4")
	req.Header.Set(models.ProviderKeyHeader, "sk-must-not-appear-in-metadata")

	want := map[string]string{
		"fi_source":    "experiment",
		"run_type":     "prompt_column",
		"template_id":  "tpl-1",
		"dataset_id":   "ds-2",
		"run_id":       "run-3",
		"workspace_id": "ws-4",
	}

	// Non-platform caller (missing or non-"true" marker) must NOT inject any metadata.
	for _, marker := range []string{"", "false"} {
		rcNonPlat := models.AcquireRequestContext()
		if marker != "" {
			rcNonPlat.Metadata[platformByokMetadata] = marker
		}
		applyPlatformMetadataHeaders(rcNonPlat, req)
		for k := range want {
			if got := rcNonPlat.Metadata[k]; got != "" {
				t.Errorf("non-platform (marker=%q) injected rc.Metadata[%q] = %q, want empty", marker, k, got)
			}
		}
		rcNonPlat.Release()
	}

	// Platform BYOK caller (key_auth_platform_byok == "true") populates metadata cleanly.
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.Metadata[platformByokMetadata] = "true"
	rc.RequestHeaders = cloneRequestHeaders(req)
	applyPlatformMetadataHeaders(rc, req)

	for k, v := range want {
		if got := rc.Metadata[k]; got != v {
			t.Errorf("rc.Metadata[%q] = %q, want %q", k, got, v)
		}
	}
	if rc.RequestHeaders.Get(models.ProviderKeyHeader) != "" {
		t.Errorf("cloneRequestHeaders retained %s", models.ProviderKeyHeader)
	}
	exported := models.ExportMetadata(rc.Metadata)
	for k, v := range want {
		if got := exported[k]; got != v {
			t.Errorf("ExportMetadata[%q] = %q, want %q", k, got, v)
		}
	}
}
