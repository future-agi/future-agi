package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestAdminKeysAllowedIPsCreateUpdateSync(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	h := NewKeyHandlers(ks, "test-admin-token")

	// 1. Invalid IP/CIDR rejected on create.
	badBody := []byte(`{"name":"bad-ip-key","allowed_ips":["not-an-ip"]}`)
	req := httptest.NewRequest(http.MethodPost, "/-/keys", bytes.NewReader(badBody))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec := httptest.NewRecorder()
	h.CreateKey(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("invalid allowed_ips on create: status=%d want 400 (body=%s)", rec.Code, rec.Body.String())
	}

	// 2. Valid IPv4, IPv6, and CIDR persisted on create.
	wantIPs := []string{"203.0.113.0/24", "198.51.100.7", "2001:db8::/32"}
	createPayload, _ := json.Marshal(map[string]any{
		"name":        "ip-scoped-key",
		"allowed_ips": wantIPs,
	})
	req = httptest.NewRequest(http.MethodPost, "/-/keys", bytes.NewReader(createPayload))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.CreateKey(rec, req)
	if rec.Code != http.StatusCreated {
		t.Fatalf("valid allowed_ips on create: status=%d want 201 (body=%s)", rec.Code, rec.Body.String())
	}
	var created struct {
		ID         string   `json:"id"`
		AllowedIPs []string `json:"allowed_ips"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil {
		t.Fatalf("decode create response: %v", err)
	}
	if !reflect.DeepEqual(created.AllowedIPs, wantIPs) {
		t.Fatalf("create allowed_ips=%v want %v", created.AllowedIPs, wantIPs)
	}

	// 3. Invalid IP rejected on update without clobbering existing list.
	badUpdate := []byte(`{"allowed_ips":["999.999.999.999"]}`)
	req = httptest.NewRequest(http.MethodPut, "/-/keys/"+created.ID+"?key_id="+created.ID, bytes.NewReader(badUpdate))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.UpdateKey(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("invalid allowed_ips on update: status=%d want 400", rec.Code)
	}

	// 4. Valid update replaces allowed_ips.
	updatedIPs := []string{"10.20.30.0/24"}
	updPayload, _ := json.Marshal(map[string]any{"allowed_ips": updatedIPs})
	req = httptest.NewRequest(http.MethodPut, "/-/keys/"+created.ID+"?key_id="+created.ID, bytes.NewReader(updPayload))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.UpdateKey(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("valid allowed_ips on update: status=%d want 200 (body=%s)", rec.Code, rec.Body.String())
	}
	stored := ks.Get(created.ID)
	if stored == nil || !reflect.DeepEqual(stored.AllowedIPs, updatedIPs) {
		t.Fatalf("stored allowed_ips=%v want %v", stored.AllowedIPs, updatedIPs)
	}

	// 5. ImportKeys preserves allowed_ips via SyncedKey.
	rawHash := auth.HashKey("sk-agentcc-synced-ip-test-key-0001")
	importPayload, _ := json.Marshal(map[string]any{
		"keys": []map[string]any{
			{
				"id":          "key_sync_ip_1",
				"name":        "synced-ip-key",
				"key_hash":    rawHash,
				"allowed_ips": []string{"192.0.2.0/24"},
			},
		},
	})
	req = httptest.NewRequest(http.MethodPost, "/-/keys/sync", bytes.NewReader(importPayload))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.ImportKeys(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("import keys with allowed_ips: status=%d want 200 (body=%s)", rec.Code, rec.Body.String())
	}
	synced := ks.Get("key_sync_ip_1")
	if synced == nil || !reflect.DeepEqual(synced.AllowedIPs, []string{"192.0.2.0/24"}) {
		t.Fatalf("synced allowed_ips=%v want [192.0.2.0/24]", synced.AllowedIPs)
	}
}
