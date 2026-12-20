package middleware

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const serviceTestBearer = "service-test-only-not-a-deployment-credential"

func serviceTestDigest(raw string) string {
	sum := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(sum[:])
}

func serviceTestAuth(t *testing.T, addr, boundOrg string) *InternalServiceAuth {
	t.Helper()
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", serviceTestDigest(serviceTestBearer))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", serviceTestDigest("next-"+serviceTestBearer))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", boundOrg)
	store := tenant.NewStore()
	if err := store.Set("org-one", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}); err != nil {
		t.Fatal(err)
	}
	if err := store.Set("org-disabled", &tenant.OrgConfig{}); err != nil {
		t.Fatal(err)
	}
	a, err := NewInternalServiceAuth(addr, store)
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func serviceTestRequest(raw, org, mode string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"openai/gpt-6-sol","messages":[{"role":"user","content":"hi"}]}`))
	r.Header.Set("Authorization", "Bearer "+raw)
	r.Header.Set("X-Org-Id", org)
	r.Header.Set("X-Workspace-Id", "workspace-one")
	r.Header.Set("x-agentcc-billing-mode", mode)
	return r
}

func serviceTestChain(a *InternalServiceAuth, internal bool, next http.Handler) http.Handler {
	h := a.Observe(RequestID(a.Authenticate(next)))
	if internal {
		h = InternalServiceListener(h)
	}
	return h
}

func TestInternalServiceIdentityRefusalsAreValueFree(t *testing.T) {
	for _, tc := range []struct {
		name     string
		org      string
		mode     string
		binding  string
		addr     string
		path     string
		internal bool
		status   int
	}{
		{name: "missing-org", mode: "managed", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "malformed-org", org: "org/one", mode: "managed", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "unknown-org", org: "org-unknown", mode: "managed", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "disabled-org", org: "org-disabled", mode: "managed", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "missing-mode", org: "org-one", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "byok-mode", org: "org-one", mode: "byok", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "any-mode", org: "org-one", mode: "any", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "bound-org", org: "org-one", mode: "managed", binding: "org-other", addr: "127.0.0.1:9001", internal: true, status: 403},
		{name: "main-listener", org: "org-one", mode: "managed", addr: "127.0.0.1:9001", status: 401},
		{name: "admin-listener", org: "org-one", mode: "managed", addr: "127.0.0.1:9001", path: "/-/config", status: 401},
		{name: "disabled-listener", org: "org-one", mode: "managed", internal: true, status: 401},
		{name: "internal-admin", org: "org-one", mode: "managed", addr: "127.0.0.1:9001", path: "/-/config", internal: true, status: 401},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := serviceTestAuth(t, tc.addr, tc.binding)
			called := false
			h := serviceTestChain(a, tc.internal, http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true }))
			r := serviceTestRequest(serviceTestBearer, tc.org, tc.mode)
			if tc.path != "" {
				r.URL.Path = tc.path
			}
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != tc.status || called {
				t.Fatalf("status=%d, reached handler=%v, want %d and false", w.Code, called, tc.status)
			}
			var body struct {
				Error struct {
					Code    string `json:"code"`
					Message string `json:"message"`
				} `json:"error"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Error.Code == "" || body.Error.Message != "Internal service request refused" {
				t.Fatalf("refusal has no stable code and value-free message: %s", w.Body.String())
			}
			for _, forbidden := range []string{serviceTestBearer, serviceTestDigest(serviceTestBearer), tc.org, "workspace-one"} {
				if forbidden != "" && strings.Contains(w.Body.String(), forbidden) {
					t.Fatal("refusal contains a request value")
				}
			}
		})
	}
}

func TestInternalServiceRotationAndAuthority(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "org-one")
	for _, raw := range []string{serviceTestBearer, "next-" + serviceTestBearer} {
		called := false
		h := serviceTestChain(a, true, KeyAuth(nil, false, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			called = true
			id, ok := KeyIdentity(r.Context())
			if !ok || id.OrgID != "org-one" || id.KeyID != "internal-service" {
				t.Fatalf("wrong authenticated identity: %+v, %v", id, ok)
			}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata[models.MetadataKeyBilling] = models.BillingPlatformFunded
			rc.Metadata["org_id"] = "wrong-org"
			if !ApplyInternalServiceIdentity(r.Context(), rc) || models.PlatformFunded(rc) || rc.Metadata["key_org_id"] != "org-one" || rc.Metadata["org_id"] != "org-one" || rc.Billing.ModeRestriction != models.BillingModeManaged {
				t.Fatal("service did not replace billing authority with the header org")
			}
			if r.Header.Get("Authorization") != "" || strings.Contains(rc.Metadata["authorization"], raw) {
				t.Fatal("raw service credential reached the request pipeline")
			}
			w.WriteHeader(http.StatusNoContent)
		})))
		w := httptest.NewRecorder()
		h.ServeHTTP(w, serviceTestRequest(raw, "org-one", "managed"))
		if w.Code != http.StatusNoContent || !called {
			t.Fatalf("rotation slot refused: %d", w.Code)
		}
	}
}

func TestInternalServiceOtherKeysGainNoHeaderAuthority(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "")
	store := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{{
		Name: "ordinary", Key: "ordinary-test-key", Owner: "user", KeyType: "byok", Metadata: map[string]string{"org_id": "org-original"},
	}}})
	called := false
	h := serviceTestChain(a, true, KeyAuth(store, true, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called = true
		id, ok := KeyIdentity(r.Context())
		if !ok || id.OrgID != "org-original" || IsInternalService(r.Context()) {
			t.Fatal("ordinary key acquired header authority")
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		if ApplyInternalServiceIdentity(r.Context(), rc) || rc.Metadata["key_workspace_id"] != "" {
			t.Fatal("ordinary key acquired workspace authority")
		}
	})))
	// A header naming another org is refused (the key's bound org is billed);
	// one naming the bound org passes with no header authority.
	w := httptest.NewRecorder()
	h.ServeHTTP(w, serviceTestRequest("ordinary-test-key", "org-one", "managed"))
	if w.Code != http.StatusForbidden || called {
		t.Fatalf("ordinary key with another org's header: %d, reached %v; want 403 and not reached", w.Code, called)
	}
	w = httptest.NewRecorder()
	h.ServeHTTP(w, serviceTestRequest("ordinary-test-key", "org-original", "managed"))
	if w.Code != http.StatusOK || !called {
		t.Fatalf("ordinary key did not pass: %d", w.Code)
	}
}

func TestInternalServiceRejectsAmbiguousHeadersAndNonBearerForms(t *testing.T) {
	for _, name := range []string{"X-Org-Id", "X-Workspace-Id", "x-agentcc-billing-mode", "Authorization", "x-api-key"} {
		t.Run(name, func(t *testing.T) {
			a := serviceTestAuth(t, "127.0.0.1:9001", "")
			r := serviceTestRequest(serviceTestBearer, "org-one", "managed")
			if name == "x-api-key" {
				r.Header.Del("Authorization")
				r.Header.Set(name, serviceTestBearer)
			} else {
				r.Header.Add(name, r.Header.Get(name))
			}
			w := httptest.NewRecorder()
			serviceTestChain(a, true, http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Fatal("ambiguous identity admitted") })).ServeHTTP(w, r)
			if w.Code < 400 {
				t.Fatalf("ambiguous identity returned %d", w.Code)
			}
		})
	}
}

func TestInternalServiceAuditContainsNoCredential(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "")
	var logs bytes.Buffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })
	for _, refuseEarly := range []bool{false, true} {
		r := serviceTestRequest(serviceTestBearer, "org-one", "managed")
		if refuseEarly {
			r.Header.Set("x-agentcc-config", "{")
		}
		w := httptest.NewRecorder()
		serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = "openai/gpt-6-sol"
			ApplyInternalServiceIdentity(r.Context(), rc)
			w.WriteHeader(http.StatusNoContent)
		})).ServeHTTP(w, r)
	}
	lines := strings.Split(strings.TrimSpace(logs.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("got %d audit rows, want one per service request", len(lines))
	}
	for _, line := range lines {
		var row map[string]any
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatal(err)
		}
		for _, field := range []string{"service_key_id", "org", "workspace", "request_id", "model", "billing_mode", "outcome"} {
			if _, ok := row[field]; !ok {
				t.Errorf("missing audit field %s", field)
			}
		}
		if row["request_id"] == "" || strings.Contains(line, serviceTestBearer) || strings.Contains(line, serviceTestDigest(serviceTestBearer)) {
			t.Fatal("audit lacks gateway id or includes credential bytes")
		}
	}
}

func TestInternalServiceInvalidOperatorConfigurationFailsClosed(t *testing.T) {
	for _, invalid := range []string{"short", strings.Repeat("A", 64), strings.Repeat("z", 64)} {
		t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", invalid)
		t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", "")
		t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", "")
		if _, err := NewInternalServiceAuth("127.0.0.1:9001", tenant.NewStore()); err == nil || strings.Contains(err.Error(), invalid) {
			t.Fatal("invalid digest did not fail closed with a value-free error")
		}
	}
}

func TestInternalServiceDownstreamRefusalsRemainValueFree(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "")
	for _, code := range []string{"managed_model_not_allowed", "error-402-v1", "managed_billing_unavailable"} {
		w := httptest.NewRecorder()
		serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			models.WriteError(w, &models.APIError{Status: http.StatusForbidden, Type: models.ErrTypePermission,
				Code: code, Message: "org-one cannot use a-private-model", Metadata: map[string]string{"org": "org-one"}})
		})).ServeHTTP(w, serviceTestRequest(serviceTestBearer, "org-one", "managed"))
		if !strings.Contains(w.Body.String(), code) || strings.Contains(w.Body.String(), "org-one") || strings.Contains(w.Body.String(), "a-private-model") {
			t.Fatal("downstream refusal lost its code or exposed request values")
		}
	}
}

// The internal-service path is Future AGI's own cloud credential only (a
// service token on the dedicated listener), never a customer key. When
// AGENTCC_INTERNAL_SERVICE_ORG binds it to one org, any other X-Org-Id is
// refused, and a repeated header is refused as invalid.
func TestInternalServiceBoundOrgRefusesAnyOtherOrgHeader(t *testing.T) {
	for _, tc := range []struct {
		name string
		orgs []string
		code string
		ok   bool
	}{
		{name: "same", orgs: []string{"org-one"}, ok: true},
		{name: "other", orgs: []string{"org-disabled"}, code: "internal_service_org_mismatch"},
		{name: "repeated", orgs: []string{"org-one", "org-disabled"}, code: "internal_service_org_invalid"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := serviceTestAuth(t, "127.0.0.1:9001", "org-one")
			called := false
			h := serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { called = true; w.WriteHeader(http.StatusNoContent) }))
			r := serviceTestRequest(serviceTestBearer, "", "managed")
			r.Header.Del("X-Org-Id")
			for _, o := range tc.orgs {
				r.Header.Add("X-Org-Id", o)
			}
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if tc.ok {
				if !called {
					t.Fatalf("bound org's own header refused: %d %s", w.Code, w.Body)
				}
				return
			}
			if called || w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), tc.code) {
				t.Fatalf("status %d called %v body %s, want 403 %s and not served", w.Code, called, w.Body, tc.code)
			}
		})
	}
}
