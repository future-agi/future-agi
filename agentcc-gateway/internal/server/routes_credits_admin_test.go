package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

func TestAdminOrgCreditsRoutesAuthAndMonotonicPush(t *testing.T) {
	s := &Server{
		cfg:           &config.Config{Admin: config.AdminConfig{Token: "test-admin-secret"}},
		orgCreditSync: credits.NewOrgCreditSyncStore(nil),
	}
	rt := NewRouter()
	s.registerCreditsAdminRoutes(rt)

	// Unauthenticated request -> 401
	req := httptest.NewRequest(http.MethodGet, "/-/orgs/org-abc/credits", nil)
	rec := httptest.NewRecorder()
	rt.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 without admin token, got %d", rec.Code)
	}

	// Monotonic PUT push -> 200 applied=true
	body := bytes.NewBufferString(`{"granted_total_micros":25000000,"version":3}`)
	req = httptest.NewRequest(http.MethodPut, "/-/orgs/org-abc/credits/granted", body)
	req.Header.Set("Authorization", "Bearer test-admin-secret")
	rec = httptest.NewRecorder()
	rt.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on PUT granted, got %d: %s", rec.Code, rec.Body.String())
	}
	var pushResp map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &pushResp); err != nil {
		t.Fatalf("decode push resp: %v", err)
	}
	if pushResp["applied"] != true || int64(pushResp["granted_micros"].(float64)) != 25000000 {
		t.Fatalf("unexpected pushResp: %+v", pushResp)
	}

	// GET snapshot -> 200 matching granted
	req = httptest.NewRequest(http.MethodGet, "/-/orgs/org-abc/credits", nil)
	req.Header.Set("Authorization", "Bearer test-admin-secret")
	rec = httptest.NewRecorder()
	rt.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on GET snapshot, got %d: %s", rec.Code, rec.Body.String())
	}
	var snap credits.OrgCreditSnapshot
	if err := json.Unmarshal(rec.Body.Bytes(), &snap); err != nil {
		t.Fatalf("decode snap: %v", err)
	}
	if snap.OrgID != "org-abc" || snap.GrantedMicros != 25000000 || snap.Version != 3 {
		t.Fatalf("unexpected snapshot: %+v", snap)
	}
}
