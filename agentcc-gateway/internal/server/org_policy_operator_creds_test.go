package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newOperatorPolicyGateway(
	t *testing.T,
	operatorCfg config.ProviderConfig,
	org *tenant.OrgConfig,
) (*Server, func() []string) {
	t.Helper()
	var (
		mu    sync.Mutex
		auths []string
	)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		auths = append(auths, r.Header.Get("Authorization"))
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id":      "chatcmpl-test",
			"object":  "chat.completion",
			"model":   "gpt-4o",
			"choices": []map[string]any{{"index": 0, "message": map[string]any{"role": "assistant", "content": "ok"}, "finish_reason": "stop"}},
		})
	}))
	t.Cleanup(upstream.Close)

	off := false
	operatorCfg.BaseURL = upstream.URL
	if operatorCfg.APIKey == "" {
		operatorCfg.APIKey = "fixture-operator-key"
	}
	if operatorCfg.APIFormat == "" {
		operatorCfg.APIFormat = "openai"
	}
	operatorCfg.AutoDiscover = &off
	operatorCfg.Local = &off

	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = operatorCfg
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "internal",
			Key:      "fixture-internal-policy-key",
			Owner:    "fixture",
			KeyType:  "internal",
			Metadata: map[string]string{"org_id": orgPolicyOrg},
		},
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("cfg.Validate: %v", err)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })

	orgs := tenant.NewStore()
	orgs.Set(orgPolicyOrg, org)
	keys := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, func() []string {
		mu.Lock()
		defer mu.Unlock()
		return append([]string(nil), auths...)
	}
}

func postInternalChat(srv *Server, model string) *httptest.ResponseRecorder {
	body := `{"model":"` + model + `","messages":[{"role":"user","content":"hi"}]}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer fixture-internal-policy-key")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func TestInternalKeyOperatorInstanceNotJudgedByOrgAttestation(t *testing.T) {
	org := &tenant.OrgConfig{
		Routing: &tenant.RoutingConfig{
			DataPolicy: &tenant.DataPolicyConfig{
				ZDR:            true,
				AllowedRegions: []string{"eu"},
			},
		},
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				Enabled:     true,
				APIKey:      "fixture-org-key",
				APIFormat:   "openai",
				Models:      []string{"gpt-4o-mini"},
				ZDRAttested: true,
				DataRegion:  "eu",
			},
		},
	}
	srv, auths := newOperatorPolicyGateway(t, config.ProviderConfig{
		Models: []string{"gpt-4o", "gpt-4o-mini"},
	}, org)

	// gpt-4o is served by the operator's openai instance; the org's own
	// ZDR and region attestations must not apply to operator credentials.
	if w := postInternalChat(srv, "gpt-4o"); w.Code != http.StatusForbidden {
		t.Fatalf("operator instance without operator attestation: status = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	if got := auths(); len(got) != 0 {
		t.Fatalf("refused operator call still hit upstream: %v", got)
	}

	// gpt-4o-mini is listed on the org's own openai instance, which carries
	// the org's credentials and is judged by the org's attestations.
	if w := postInternalChat(srv, "gpt-4o-mini"); w.Code != http.StatusOK {
		t.Fatalf("org instance with org attestation: status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	got := auths()
	if len(got) != 1 || got[0] != "Bearer fixture-org-key" {
		t.Fatalf("org instance upstream auth = %v, want [Bearer fixture-org-key]", got)
	}
}

func TestInternalKeyOperatorInstanceJudgedByOperatorAttestation(t *testing.T) {
	for _, tc := range []struct {
		name       string
		zdr        bool
		region     string
		wantStatus int
	}{
		{name: "attested in region", zdr: true, region: "eu", wantStatus: http.StatusOK},
		{name: "unattested", zdr: false, region: "eu", wantStatus: http.StatusForbidden},
		{name: "wrong region", zdr: true, region: "us", wantStatus: http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			org := &tenant.OrgConfig{
				Routing: &tenant.RoutingConfig{
					DataPolicy: &tenant.DataPolicyConfig{
						ZDR:            true,
						AllowedRegions: []string{"eu"},
					},
				},
			}
			srv, auths := newOperatorPolicyGateway(t, config.ProviderConfig{
				Models:      []string{"gpt-4o"},
				ZDRAttested: tc.zdr,
				DataRegion:  tc.region,
			}, org)

			w := postInternalChat(srv, "gpt-4o")
			if w.Code != tc.wantStatus {
				t.Fatalf("status = %d, want %d; body=%s", w.Code, tc.wantStatus, w.Body.String())
			}
			got := auths()
			if tc.wantStatus == http.StatusOK {
				if len(got) != 1 || got[0] != "Bearer fixture-operator-key" {
					t.Fatalf("operator upstream auth = %v, want [Bearer fixture-operator-key]", got)
				}
			} else if len(got) != 0 {
				t.Fatalf("refused call hit upstream: %v", got)
			}
		})
	}
}
