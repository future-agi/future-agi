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
	send := func(method, path, body, roleHeader, role string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
		req.Header.Set("X-Org-Id", "org-roles")
		req.Header.Set("X-User-ID", "u-workspace-admin")
		req.Header.Set(roleHeader, role)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}
	createShared := `{"provider":"xai","label":"Shared","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"test-fixture-shared-role","models":["gpt-4o"]}`

	for _, header := range []string{"X-Account-Pool-Role", "X-User-Role"} {
		if w := send(http.MethodPost, "/-/account-pools", createShared, header, "workspace_admin"); w.Code != http.StatusForbidden {
			t.Fatalf("%s workspace_admin create workspace_pool = %d, want 403; body=%s", header, w.Code, w.Body.String())
		}
		if w := send(http.MethodPost, "/-/account-pools/policy", `{"strategy":"round_robin"}`, header, "workspace_admin"); w.Code != http.StatusForbidden {
			t.Fatalf("%s workspace_admin update policy = %d, want 403; body=%s", header, w.Code, w.Body.String())
		}
	}

	if w := send(http.MethodPost, "/-/account-pools", createShared, "X-User-Role", "admin"); w.Code != http.StatusOK {
		t.Fatalf("admin create workspace_pool = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}
