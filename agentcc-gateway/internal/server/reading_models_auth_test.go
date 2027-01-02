package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The reading forwarder's key check depends on GET /v1/models staying behind the key gate.
func TestModelsEndpointReadingKeyGate(t *testing.T) {
	const orgID = "11111111-1111-4111-8111-111111111111"
	adminBearer := bindingAdminToken
	unknownBearer := "reading-models-unknown-999"

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = adminBearer
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(orgID, &tenant.OrgConfig{})
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)

	adminReq := func(method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+adminBearer)
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Mirror sandbox_ephemeral_key.py: one model, grant spend cap, no scopes entry.
	createBody := `{"name":"sandbox-reading-run-1","owner":"simulate-sandbox","models":["gpt-4o"],` +
		`"metadata":{"org_id":"` + orgID + `","organization_id":"` + orgID + `",` +
		`"budget_limit_usd":"5.00","budget_period":"grant","scope":"simulate_sandbox",` +
		`"run_id":"reading-run-1","ephemeral":"true"}}`
	created := adminReq(http.MethodPost, "/-/keys", createBody)
	if created.Code != http.StatusCreated {
		t.Fatalf("POST /-/keys = %d %s, want 201", created.Code, created.Body.String())
	}
	var keyResp struct {
		ID  string `json:"id"`
		Key string `json:"key"`
	}
	if err := json.Unmarshal(created.Body.Bytes(), &keyResp); err != nil {
		t.Fatalf("decode create key response %q: %v", created.Body.String(), err)
	}
	if keyResp.ID == "" || keyResp.Key == "" {
		t.Fatalf("missing id/key in create response: %s", created.Body.String())
	}

	getModels := func(headers map[string]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	assertInvalidAPIKey := func(label string, w *httptest.ResponseRecorder) {
		t.Helper()
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("%s: status = %d, want 401; body: %s", label, w.Code, w.Body.String())
		}
		var errResp models.ErrorResponse
		if err := json.Unmarshal(w.Body.Bytes(), &errResp); err != nil {
			t.Fatalf("%s: unmarshal 401 body %q: %v", label, w.Body.String(), err)
		}
		if errResp.Error.Code != "invalid_api_key" {
			t.Fatalf("%s: error.code = %q, want invalid_api_key", label, errResp.Error.Code)
		}
	}

	for _, tc := range []struct {
		name    string
		headers map[string]string
	}{
		{name: "active bearer", headers: map[string]string{"Authorization": "Bearer " + keyResp.Key}},
		{name: "active x-api-key", headers: map[string]string{"x-api-key": keyResp.Key}},
	} {
		w := getModels(tc.headers)
		if w.Code != http.StatusOK {
			t.Fatalf("GET /v1/models (%s) = %d, want 200; body: %s", tc.name, w.Code, w.Body.String())
		}
	}

	revoked := adminReq(http.MethodDelete, "/-/keys/"+keyResp.ID, "")
	if revoked.Code != http.StatusOK {
		t.Fatalf("DELETE /-/keys/%s = %d %s, want 200", keyResp.ID, revoked.Code, revoked.Body.String())
	}

	assertInvalidAPIKey("revoked bearer", getModels(map[string]string{"Authorization": "Bearer " + keyResp.Key}))
	assertInvalidAPIKey("revoked x-api-key", getModels(map[string]string{"x-api-key": keyResp.Key}))
	assertInvalidAPIKey("unknown bearer", getModels(map[string]string{"Authorization": "Bearer " + unknownBearer}))
	assertInvalidAPIKey("unknown x-api-key", getModels(map[string]string{"x-api-key": unknownBearer}))
}
