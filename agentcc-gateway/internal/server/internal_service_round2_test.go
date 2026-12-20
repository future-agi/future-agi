package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestInternalServiceEligibilityAuthorizationSeam(t *testing.T) {
	g, _ := identGateway(t, nil)
	serviceAuth, err := middleware.NewInternalServiceAuth(g.srv.cfg.Security.InternalListenAddr, g.tenants)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, path, credential string
		internal               bool
		status                 int
	}{
		{"service", "/-/orgs/org-named/managed/eligibility", identTestBearer, true, 204},
		{"mismatch", "/-/orgs/org-m/managed/eligibility", identTestBearer, true, 403},
		{"public", "/-/orgs/org-named/managed/eligibility", identTestBearer, false, 401},
		{"obsolete-route", "/internal/managed/eligibility", identTestBearer, true, 401},
		{"ordinary", "/-/orgs/org-named/managed/eligibility", managedOrgKey, true, 401},
		{"admin", "/-/orgs/org-named/managed/eligibility", adminToken, false, 204},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := serviceAuth.Observe(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				org := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/-/orgs/"), "/managed/eligibility")
				// ELIG calls this branch before its unchanged admin fallback.
				if handled, allowed := g.srv.authorizeManagedEligibilityService(w, r, org); handled {
					if allowed {
						w.WriteHeader(http.StatusNoContent)
					}
					return
				}
				if g.srv.checkAdminAuth(w, r) {
					w.WriteHeader(http.StatusNoContent)
				}
			}))
			if tc.internal {
				h = middleware.InternalServiceListener(h)
			}
			r := httptest.NewRequest(http.MethodPost, tc.path, nil)
			r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
			r.Header.Set("Authorization", "Bearer "+tc.credential)
			r.Header.Set("X-Org-Id", "org-named")
			r.Header.Set("x-agentcc-billing-mode", "managed")
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != tc.status {
				t.Fatalf("status=%d, want %d: %s", w.Code, tc.status, w.Body.String())
			}
		})
	}
	if g.managed.calls() != 0 || len(g.outbox("org-named")) != 0 {
		t.Fatal("authorization seam dispatched or settled")
	}
}

func TestInternalServiceSettlementWorkspaceIsValidatedHeaderOnly(t *testing.T) {
	g, _ := identGateway(t, nil)
	// Forging the fields in the request body never reaches settlement: the managed allowlist refuses
	// unknown top-level fields outright (400 unsupported_field_for_managed).
	forged := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"openai/gpt-6-sol","messages":[{"role":"user","content":"hi"}],"request_origin":"forged-body","workspace_id":"forged-body"}`))
	forged.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
	forged.Header.Set("Authorization", "Bearer "+identTestBearer)
	forged.Header.Set("X-Org-Id", "org-named")
	forged.Header.Set("x-agentcc-billing-mode", "managed")
	fw := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(fw, forged)
	if fw.Code != http.StatusBadRequest || !strings.Contains(fw.Body.String(), "unsupported_field_for_managed") || len(g.outbox("org-named")) != 0 {
		t.Fatalf("body-forged origin/workspace: status=%d body=%s", fw.Code, fw.Body.String())
	}
	for _, tc := range []struct {
		credential, workspace, org string
	}{
		{identTestBearer, "workspace-named", "org-named"},
		{identTestBearer, "", "org-named"},
		{managedOrgKey, "workspace-forged", "org-m"},
	} {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"openai/gpt-6-sol","messages":[{"role":"user","content":"hi"}],"metadata":{"request_origin":"fa_internal_service","key_workspace_id":"forged-body"}}`))
		r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
		r.Header.Set("Authorization", "Bearer "+tc.credential)
		// The service credential names its org; an ordinary key may only name its own bound org.
		orgHeader := "org-named"
		if tc.credential == managedOrgKey {
			orgHeader = tc.org
		}
		r.Header.Set("X-Org-Id", orgHeader)
		if tc.workspace != "" {
			r.Header.Set("X-Workspace-Id", tc.workspace)
		}
		r.Header.Set("x-agentcc-billing-mode", "managed")
		r.Header.Set("x-agentcc-metadata", `{"request_origin":"forged-header","key_workspace_id":"forged-header"}`)
		r.Header.Set("Request-Origin", "forged-header")
		w := httptest.NewRecorder()
		g.srv.internalServer.Handler.ServeHTTP(w, r)
		if w.Code != http.StatusOK {
			t.Fatalf("request returned %d: %s", w.Code, w.Body.String())
		}
		found := false
		for _, row := range g.outbox(tc.org) {
			if row["request_id"] != w.Header().Get("x-agentcc-request-id") {
				continue
			}
			found = true
			workspace, present := row["workspace_id"]
			want := tc.workspace
			if tc.credential != identTestBearer {
				want = ""
			}
			if workspace != want || present != (want != "") {
				t.Fatalf("workspace=%q present=%v, want %q", workspace, present, want)
			}
		}
		if !found {
			t.Fatal("missing settlement")
		}
	}
}

func TestInternalServiceRequestOriginCannotComeFromCallerMetadata(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	r.Header.Set("x-agentcc-metadata", `{"request_origin":"fa_internal_service"}`)
	applyCallerMetadata(rc, r, []byte(`{"request_origin":"fa_internal_service"}`))
	if rc.Metadata["request_origin"] != "" || rc.RequestOrigin() != "" {
		t.Fatal("ordinary request acquired service origin")
	}
	for _, name := range []string{"request_origin", "REQUEST_ORIGIN", "Request_Origin"} {
		if !isBlockedMetadataKey(name) {
			t.Fatalf("origin metadata is not reserved: %s", name)
		}
	}
}
