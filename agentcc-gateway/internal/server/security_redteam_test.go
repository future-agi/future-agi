package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

func TestSecurityRedTeam_NonChatKeyModelAndAccessGroupACL(t *testing.T) {
	checker := routing.NewAccessGroupChecker(config.AccessGroupsConfig{
		"restricted": {
			Models: []string{"allowed-model"},
		},
	})
	h := &Handlers{
		accessGroupChecker: checker,
	}

	// Restricted access group key attempting to call unauthorized model.
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "forbidden-frontier-model"
	rc.Metadata["key_access_groups"] = "restricted"

	if apiErr := h.enforceKeyModelACL(context.Background(), rc); apiErr == nil || apiErr.Status != http.StatusForbidden {
		t.Fatalf("expected 403 for disallowed access-group model, got %+v", apiErr)
	}

	// Allowed access-group model passes.
	rc.Model = "allowed-model"
	if apiErr := h.enforceKeyModelACL(context.Background(), rc); apiErr != nil {
		t.Fatalf("expected nil for allowed access-group model, got %+v", apiErr)
	}

	// Per-key allowed_models restriction blocks disallowed model even when access groups are unset.
	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	rc2.Model = "text-embedding-3-large"
	rc2.Metadata[metaKeyAllowedModels] = "text-embedding-3-small"

	if apiErr := h.enforceKeyModelACL(context.Background(), rc2); apiErr == nil || apiErr.Status != http.StatusForbidden {
		t.Fatalf("expected 403 for model outside allowed_models, got %+v", apiErr)
	}

	rc2.Model = "text-embedding-3-small"
	if apiErr := h.enforceKeyModelACL(context.Background(), rc2); apiErr != nil {
		t.Fatalf("expected nil for model inside allowed_models, got %+v", apiErr)
	}
}

func TestSecurityRedTeam_NonChatHTTPHandlersEnforceKeyModelAndGroupACL(t *testing.T) {
	upstream := startACLUpstream(t)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"restricted": {Models: []string{"m-chat"}},
	}
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "restricted-nonchat",
		Key:      "sk-redteam-restricted",
		Owner:    "redteam",
		KeyType:  "byok",
		Models:   []string{"m-chat"},
		Metadata: map[string]string{"org_id": aclEveryOrg, "access_groups": "restricted"},
	}}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "operator-key",
		APIFormat: "openai",
		Models:    aclModels,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(aclEveryOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "org-key", Enabled: true, Models: aclModels},
	}})
	keyStore := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	mpBody, mpCT := multipartAudio(t)
	cases := []struct {
		name        string
		path        string
		contentType string
		body        string
	}{
		{"embeddings", "/v1/embeddings", "application/json", `{"model":"m-embed","input":"hello"}`},
		{"images_generations", "/v1/images/generations", "application/json", `{"model":"m-image","prompt":"cat"}`},
		{"completions", "/v1/completions", "application/json", `{"model":"gpt-4o","prompt":"hi"}`},
		{"responses", "/v1/responses", "application/json", `{"model":"gpt-4o","input":"hi"}`},
		{"audio_speech", "/v1/audio/speech", "application/json", `{"model":"m-tts","input":"hi","voice":"alloy"}`},
		{"audio_transcriptions", "/v1/audio/transcriptions", mpCT, mpBody},
		{"audio_translations", "/v1/audio/translations", mpCT, mpBody},
		{"rerank", "/v1/rerank", "application/json", `{"model":"m-rerank","query":"q","documents":["a"]}`},
		{"ocr", "/v1/ocr", "application/json", `{"model":"m-ocr","document":{"type":"document_url","document_url":"https://example.com/a.pdf"}}`},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, tc.path, bytes.NewBufferString(tc.body))
			req.Header.Set("Authorization", "Bearer sk-redteam-restricted")
			req.Header.Set("Content-Type", tc.contentType)
			rec := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(rec, req)

			if rec.Code != http.StatusForbidden {
				t.Fatalf("%s: expected 403 Forbidden for restricted key, got %d body=%s", tc.name, rec.Code, rec.Body.String())
			}
			if rec.Header().Get("X-Content-Type-Options") != "nosniff" {
				t.Fatalf("%s: expected X-Content-Type-Options: nosniff, got %q", tc.name, rec.Header().Get("X-Content-Type-Options"))
			}
		})
	}
	if calls := upstream.calls.Load(); calls != 0 {
		t.Fatalf("restricted key reached upstream provider %d times; expected 0", calls)
	}
}

func TestSecurityRedTeam_CredentialQueryEchoAndValuelessRedaction(t *testing.T) {
	secret := "redteam-query-secret-9988776655"
	errText := "upstream request to https://api.vendor.test/v1/chat?api_key=" + secret + " failed; echoed value=" + secret
	redacted := models.RedactCredentials(errText)
	if strings.Contains(redacted, secret) {
		t.Fatalf("expected query secret and its outside-URL echo to be scrubbed, got: %q", redacted)
	}

	// Valueless query parameter carrying an embedded URL with userinfo.
	pw := "redteam-nested-pass-44332211"
	nested := "failed GET https://proxy.test/go?https://admin:" + pw + "@internal.test/path"
	redactedNested := models.RedactCredentials(nested)
	if strings.Contains(redactedNested, pw) {
		t.Fatalf("expected embedded valueless-query URL credential to be scrubbed, got: %q", redactedNested)
	}
}

func TestSecurityRedTeam_CacheOrgPartitionIsolation(t *testing.T) {
	orgA := cache.OrgScope("org-tenant-alpha")
	orgB := cache.OrgScope("org-tenant-beta")
	noOrg := cache.OrgScope("")

	if orgA == orgB || orgA == noOrg || orgB == noOrg {
		t.Fatalf("cache partition collision detected: orgA=%q orgB=%q noOrg=%q", orgA, orgB, noOrg)
	}
	if noOrg != cache.NoOrgScope {
		t.Fatalf("empty org should map to NoOrgScope (%q), got %q", cache.NoOrgScope, noOrg)
	}
}

func TestSecurityRedTeam_NetguardSSRFBlocksMetadataAndPrivateIPs(t *testing.T) {
	blockedHosts := []string{
		"metadata.google.internal",
		"metadata.goog",
		"instance-data",
		"instance-data.ec2.internal",
	}
	for _, host := range blockedHosts {
		if !netguard.IsMetadataHost(host) {
			t.Errorf("expected metadata host %q blocked", host)
		}
	}

	blockedIPs := []string{
		"169.254.169.254",
		"168.63.129.16",
		"100.100.100.200",
		"127.0.0.1",
		"0.0.0.0",
		"10.0.0.1",
		"172.16.0.1",
		"192.168.1.1",
		"::1",
		"fe80::1",
		"fc00::1",
		"fd00:ec2::254",
		"::ffff:169.254.169.254",
		"64:ff9b::169.254.169.254",
		"2002:a9fe:a9fe::1",
	}
	for _, ipStr := range blockedIPs {
		ip := net.ParseIP(ipStr)
		if ip == nil {
			t.Fatalf("failed to parse test IP %q", ipStr)
		}
		if netguard.Classify(ip).Allowed(false) {
			t.Errorf("expected SSRF IP %q to be blocked when allowPrivate=false", ipStr)
		}
	}
}

func TestSecurityRedTeam_MediaTokenizerScalesLargeAudioAndFileParts(t *testing.T) {
	largeAudio := strings.Repeat("A", 1<<20) // 1 MiB inline audio payload
	content, _ := json.Marshal([]map[string]any{
		{"type": "input_audio", "input_audio": map[string]string{"data": largeAudio, "format": "wav"}},
	})
	tokens := tokenizer.EstimateTokens([]models.Message{{Role: "user", Content: content}})
	if tokens <= tokenizer.MediaPartTokens*2 {
		t.Fatalf("large 1 MiB audio part undercounted at %d tokens (flat floor %d)", tokens, tokenizer.MediaPartTokens)
	}
}

func TestSecurityRedTeam_CORSWildcardNeverAllowsCredentialsAndSecurityHeadersSet(t *testing.T) {
	corsMw := middleware.CORS(config.CORSConfig{
		AllowedOrigins:   []string{"*"},
		AllowCredentials: true,
	})
	secMw := middleware.SecurityHeaders()(corsMw(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})))

	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Origin", "https://evil.attacker.example")
	rec := httptest.NewRecorder()
	secMw.ServeHTTP(rec, req)

	if rec.Header().Get("Access-Control-Allow-Credentials") == "true" {
		t.Fatalf("wildcard CORS must NEVER emit Access-Control-Allow-Credentials: true")
	}
	if rec.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("expected X-Content-Type-Options: nosniff, got %q", rec.Header().Get("X-Content-Type-Options"))
	}
}

func TestSecurityRedTeam_RecoveryMiddlewarePreventsPanicDoS(t *testing.T) {
	handler := middleware.Recovery(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		panic("simulated untrusted input panic")
	}))
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("expected 500 on panic recovery, got %d", rec.Code)
	}
}

func TestSecurityRedTeam_NonChatConditionalModelOverrideACL(t *testing.T) {
	const (
		providerID     = "oai-ome1060"
		allowedModel   = "ome1060-allowed"
		disallowedMod  = "ome1060-disallowed"
		restrictedKey  = "fixture-ome1060-restricted"
		unrestrictedKy = "fixture-ome1060-both"
	)
	up := startOKHost(t, providerID, []string{allowedModel, disallowedMod})
	cfg := config.DefaultConfig()
	off := false
	cfg.Providers[providerID] = config.ProviderConfig{
		APIFormat:    "openai",
		BaseURL:      up.URL,
		Models:       []string{allowedModel, disallowedMod},
		AutoDiscover: &off,
		Local:        &off,
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		ome1005Key("ome1060-restricted", nil, allowedModel),
		ome1005Key("ome1060-both", nil, allowedModel, disallowedMod),
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	mdb := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, nil, mdb, nil, nil)
	releaseTestServer(t, srv)
	cr, err := routing.NewConditionalRouter([]config.ConditionalRouteConfig{
		{
			Name:     "redirect-to-disallowed",
			Priority: 10,
			Condition: config.ConditionConfig{
				Field: "model",
				Op:    "$eq",
				Value: allowedModel,
			},
			Action: config.RouteActionConfig{
				Provider:      providerID,
				ModelOverride: disallowedMod,
			},
		},
	})
	if err != nil {
		t.Fatalf("conditional router: %v", err)
	}
	srv.handlers.conditionalRouter.Store(cr)
	srv.ready.Store(true)

	endpoints := []struct {
		name string
		path string
		body string
	}{
		{"embeddings", "/v1/embeddings", `{"model":"` + allowedModel + `","input":"hi"}`},
		{"completions", "/v1/completions", `{"model":"` + allowedModel + `","prompt":"hi"}`},
		{"responses", "/v1/responses", `{"model":"` + allowedModel + `","input":"hi"}`},
	}
	for _, ep := range endpoints {
		t.Run(ep.name, func(t *testing.T) {
			w := objCall(t, srv, "POST", ep.path, restrictedKey, ep.body, nil)
			if w.Code != http.StatusForbidden {
				t.Fatalf("%s: restricted key with conditional ModelOverride to disallowed model got %d, want 403: %s", ep.name, w.Code, w.Body.String())
			}
		})
	}
	if seen, _ := up.calls(); len(seen) != 0 {
		t.Fatalf("expected 0 upstream calls for refused conditional overrides, got %v", seen)
	}
}
