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

func TestAdminKeysAllowedIPsCreateUpdateClearVersionAndSync(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	h := NewKeyHandlers(ks, "test-admin-token")

	// 1. Invalid IP/CIDR rejected on create without creating a key.
	badCreate := []byte(`{"name":"bad-ip-key","allowed_ips":["not-an-ip"]}`)
	req := httptest.NewRequest(http.MethodPost, "/-/keys", bytes.NewReader(badCreate))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec := httptest.NewRecorder()
	h.CreateKey(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("invalid allowed_ips on create: status=%d want 400 (body=%s)", rec.Code, rec.Body.String())
	}
	if ks.Count() != 0 {
		t.Fatalf("invalid create must not persist a key, got count=%d", ks.Count())
	}

	// 2. Valid IPv4, IPv6, and CIDR persisted on create and returned on GET.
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

	req = httptest.NewRequest(http.MethodGet, "/-/keys/"+created.ID+"?key_id="+created.ID, nil)
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.GetKey(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("get key: status=%d want 200", rec.Code)
	}
	var fetched struct {
		AllowedIPs []string `json:"allowed_ips"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &fetched); err != nil {
		t.Fatalf("decode get response: %v", err)
	}
	if !reflect.DeepEqual(fetched.AllowedIPs, wantIPs) {
		t.Fatalf("get allowed_ips=%v want %v", fetched.AllowedIPs, wantIPs)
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
	if got := ks.Get(created.ID).AllowedIPs; !reflect.DeepEqual(got, wantIPs) {
		t.Fatalf("failed update mutated allowed_ips to %v, want %v", got, wantIPs)
	}

	// 4. Valid versioned update replaces allowed_ips; stale version cannot clobber it.
	updatedIPs := []string{"10.20.30.0/24"}
	updPayload, _ := json.Marshal(map[string]any{"allowed_ips": updatedIPs})
	req = httptest.NewRequest(http.MethodPut, "/-/keys/"+created.ID+"?key_id="+created.ID+"&sync_version=5", bytes.NewReader(updPayload))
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

	stalePayload, _ := json.Marshal(map[string]any{"allowed_ips": []string{"192.0.2.99"}})
	req = httptest.NewRequest(http.MethodPut, "/-/keys/"+created.ID+"?key_id="+created.ID+"&sync_version=3", bytes.NewReader(stalePayload))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.UpdateKey(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("stale versioned update: status=%d want 200", rec.Code)
	}
	if got := ks.Get(created.ID).AllowedIPs; !reflect.DeepEqual(got, updatedIPs) {
		t.Fatalf("stale sync_version overwrote allowed_ips to %v, want %v", got, updatedIPs)
	}

	// 5. Clearing allowed_ips with [] removes restrictions.
	clearPayload := []byte(`{"allowed_ips":[]}`)
	req = httptest.NewRequest(http.MethodPut, "/-/keys/"+created.ID+"?key_id="+created.ID+"&sync_version=6", bytes.NewReader(clearPayload))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.UpdateKey(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("clear allowed_ips on update: status=%d want 200 (body=%s)", rec.Code, rec.Body.String())
	}
	if got := ks.Get(created.ID).AllowedIPs; len(got) != 0 {
		t.Fatalf("cleared allowed_ips=%v want empty", got)
	}

	// 6. ImportKeys preserves valid allowed_ips via SyncedKey and rejects invalid entries.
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

	badImportPayload, _ := json.Marshal(map[string]any{
		"keys": []map[string]any{
			{
				"id":          "key_sync_ip_bad",
				"name":        "synced-bad-ip-key",
				"key_hash":    auth.HashKey("sk-agentcc-synced-ip-test-key-bad"),
				"allowed_ips": []string{"bad-cidr/99"},
			},
		},
	})
	req = httptest.NewRequest(http.MethodPost, "/-/keys/sync", bytes.NewReader(badImportPayload))
	req.Header.Set("Authorization", "Bearer test-admin-token")
	rec = httptest.NewRecorder()
	h.ImportKeys(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("import keys with invalid allowed_ips: status=%d want 400 (body=%s)", rec.Code, rec.Body.String())
	}
}
