package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// A tenant cannot grant the end_users permission: it is control-plane
// metadata, so the admin update (what a tenant's key edit reaches) refuses a
// change to it with 409 reserved_metadata, and so does a create that is not
// the platform's.
func TestKeyAdminUpdate_CannotGrantEndUsers(t *testing.T) {
	h := newTestHandlers("admin-secret")
	key, _ := h.keyStore.Create("k", "", nil, nil, map[string]string{"org_id": "org-a", "user_id": "u1"})
	if key == nil {
		t.Fatal("no key")
	}
	req := httptest.NewRequest(http.MethodPut, "/-/keys?key_id="+key.ID, strings.NewReader(`{"metadata":{"end_users":"true"}}`))
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	h.UpdateKey(rec, req)
	if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "reserved_metadata") || !strings.Contains(rec.Body.String(), "end_users") {
		t.Fatalf("granting end_users: %d %s, want 409 reserved_metadata naming end_users", rec.Code, rec.Body.String())
	}
	if h.keyStore.AllowsEndUsers(h.keyStore.Get(key.ID)) {
		t.Fatal("the refused update granted end_users")
	}
}
