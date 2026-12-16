package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"testing"
)

// An organization's account pool is managed by its Admins and Owners. A
// workspace role such as "workspace_admin" is an organization Member, so the
// control-plane proxy passing it does not make the caller a pool admin.
func TestAccountPoolAdminRolesAreOrganizationAdminAndOwner(t *testing.T) {
	for role, want := range map[string]bool{
		"admin":           true,
		"Admin":           true,
		"owner":           true,
		" OWNER ":         true,
		"workspace_admin": false,
		"member":          false,
		"viewer":          false,
		"":                false,
	} {
		if got := isAccountPoolAdminRole(role); got != want {
			t.Errorf("isAccountPoolAdminRole(%q) = %v, want %v", role, got, want)
		}
	}
}

func TestAccountPoolProxyWorkspaceAdminCannotManageThePool(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	send := func(method, path, body, role string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
		req.Header.Set("X-Org-Id", "org-roles")
		req.Header.Set("X-Account-Pool-User-Id", "u-workspace-admin")
		req.Header.Set("X-Account-Pool-Role", role)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}
	createShared := `{"provider":"xai","label":"Shared","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"test-fixture-shared-role","models":["grok-4.5"]}`

	if w := send(http.MethodPost, "/-/account-pools", createShared, "workspace_admin"); w.Code != http.StatusForbidden {
		t.Fatalf("workspace_admin create workspace_pool = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	if w := send(http.MethodPost, "/-/account-pools/policy", `{"strategy":"round_robin"}`, "workspace_admin"); w.Code != http.StatusForbidden {
		t.Fatalf("workspace_admin update policy = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	if w := send(http.MethodPost, "/-/account-pools", createShared, "admin"); w.Code != http.StatusOK {
		t.Fatalf("admin create workspace_pool = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}
