package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// helper: create empty keystore with admin token
func newTestHandlers(adminToken string) *KeyHandlers {
	cfg := config.AuthConfig{Keys: []config.AuthKeyConfig{}}
	ks := auth.NewKeyStore(cfg)
	return NewKeyHandlers(ks, testAdminBearerCheck(adminToken))
}

// helper: create keystore pre-loaded with keys
func newTestHandlersWithKeys(adminToken string, keys []config.AuthKeyConfig) *KeyHandlers {
	cfg := config.AuthConfig{Keys: keys}
	ks := auth.NewKeyStore(cfg)
	return NewKeyHandlers(ks, testAdminBearerCheck(adminToken))
}

// helper: set admin auth header
func setAdminAuth(req *http.Request, token string) {
	req.Header.Set("Authorization", "Bearer "+token)
}

// --- ListKeys Tests ---

func TestListKeys_Empty(t *testing.T) {
	h := newTestHandlers("admin-secret")

	req := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.ListKeys(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d", rec.Code)
	}

	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	if body["object"] != "list" {
		t.Errorf("expected object=list, got %v", body["object"])
	}

	data, ok := body["data"].([]interface{})
	if !ok {
		t.Fatalf("expected data to be an array, got %T", body["data"])
	}
	if len(data) != 0 {
		t.Errorf("expected empty data array, got %d items", len(data))
	}
}

func TestListKeys_WithKeys(t *testing.T) {
	h := newTestHandlersWithKeys("admin-secret", []config.AuthKeyConfig{
		{Name: "key-a", Key: "sk-agentcc-aaaa", Owner: "alice"},
		{Name: "key-b", Key: "sk-agentcc-bbbb", Owner: "bob"},
	})

	req := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.ListKeys(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d", rec.Code)
	}

	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	data, ok := body["data"].([]interface{})
	if !ok {
		t.Fatalf("expected data to be an array, got %T", body["data"])
	}
	if len(data) != 2 {
		t.Errorf("expected 2 keys, got %d", len(data))
	}

	// Verify each item has expected fields
	for i, item := range data {
		keyObj, ok := item.(map[string]interface{})
		if !ok {
			t.Fatalf("data[%d] is not an object", i)
		}
		if _, exists := keyObj["id"]; !exists {
			t.Errorf("data[%d] missing 'id' field", i)
		}
		if _, exists := keyObj["name"]; !exists {
			t.Errorf("data[%d] missing 'name' field", i)
		}
		if keyObj["status"] != "active" {
			t.Errorf("data[%d] expected status=active, got %v", i, keyObj["status"])
		}
	}
}

func TestListKeys_RequiresAdminToken(t *testing.T) {
	h := newTestHandlers("admin-secret")

	// No auth header
	req := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	rec := httptest.NewRecorder()

	h.ListKeys(rec, req)

	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected status 401, got %d", rec.Code)
	}

	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}
	if body["error"] != "unauthorized - admin token required" {
		t.Errorf("unexpected error message: %v", body["error"])
	}

	// Wrong token
	req2 := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	setAdminAuth(req2, "wrong-token")
	rec2 := httptest.NewRecorder()

	h.ListKeys(rec2, req2)

	if rec2.Code != http.StatusUnauthorized {
		t.Fatalf("expected status 401 with wrong token, got %d", rec2.Code)
	}
}

func TestListKeys_NoAdminToken(t *testing.T) {
	// When adminToken is empty, requests are rejected with 403.
	h := newTestHandlers("")

	req := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	// No auth header set
	rec := httptest.NewRecorder()

	h.ListKeys(rec, req)

	if rec.Code != http.StatusForbidden {
		t.Fatalf("expected status 403 (no admin token configured), got %d", rec.Code)
	}
}

// --- CreateKey Tests ---

func TestCreateKey_Success(t *testing.T) {
	h := newTestHandlers("admin-secret")

	payload := `{"name":"test-key","owner":"tester","models":["gpt-4"],"providers":["openai"],"metadata":{"env":"test"}}`
	req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.CreateKey(rec, req)

	if rec.Code != http.StatusCreated {
		t.Fatalf("expected status 201, got %d; body: %s", rec.Code, rec.Body.String())
	}

	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	// Check key field starts with sk-agentcc-
	rawKey, ok := body["key"].(string)
	if !ok || rawKey == "" {
		t.Fatalf("expected 'key' field in response, got %v", body["key"])
	}
	if !strings.HasPrefix(rawKey, "sk-agentcc-") {
		t.Errorf("expected key to start with 'sk-agentcc-', got %q", rawKey)
	}

	// Check other fields
	if body["name"] != "test-key" {
		t.Errorf("expected name=test-key, got %v", body["name"])
	}
	if body["owner"] != "tester" {
		t.Errorf("expected owner=tester, got %v", body["owner"])
	}
	if body["status"] != "active" {
		t.Errorf("expected status=active, got %v", body["status"])
	}
	if _, exists := body["id"]; !exists {
		t.Error("expected 'id' field in response")
	}
	if _, exists := body["key_prefix"]; !exists {
		t.Error("expected 'key_prefix' field in response")
	}
	if _, exists := body["created_at"]; !exists {
		t.Error("expected 'created_at' field in response")
	}

	// Check models array
	models, ok := body["models"].([]interface{})
	if !ok {
		t.Fatalf("expected models to be an array, got %T", body["models"])
	}
	if len(models) != 1 || models[0] != "gpt-4" {
		t.Errorf("expected models=[gpt-4], got %v", models)
	}

	// Check providers array
	providers, ok := body["providers"].([]interface{})
	if !ok {
		t.Fatalf("expected providers to be an array, got %T", body["providers"])
	}
	if len(providers) != 1 || providers[0] != "openai" {
		t.Errorf("expected providers=[openai], got %v", providers)
	}
}

func TestCreateKey_MissingName(t *testing.T) {
	h := newTestHandlers("admin-secret")

	payload := `{"owner":"tester"}`
	req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.CreateKey(rec, req)

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected status 400, got %d; body: %s", rec.Code, rec.Body.String())
	}

	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	errObj, ok := body["error"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected error object in response, got %T: %v", body["error"], body["error"])
	}
	if errObj["code"] != "missing_name" {
		t.Errorf("expected error code=missing_name, got %v", errObj["code"])
	}
}

func TestCreateKey_RequiresAdmin(t *testing.T) {
	h := newTestHandlers("admin-secret")

	payload := `{"name":"test-key","owner":"tester"}`
	req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	// No admin auth
	rec := httptest.NewRecorder()

	h.CreateKey(rec, req)

	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected status 401, got %d", rec.Code)
	}
}

// --- GetKey Tests ---

func TestGetKey_Success(t *testing.T) {
	h := newTestHandlers("admin-secret")

	// First create a key
	payload := `{"name":"get-test","owner":"tester"}`
	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	createReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(createReq, "admin-secret")
	createRec := httptest.NewRecorder()
	h.CreateKey(createRec, createReq)

	if createRec.Code != http.StatusCreated {
		t.Fatalf("create failed: %d %s", createRec.Code, createRec.Body.String())
	}

	var created map[string]interface{}
	json.Unmarshal(createRec.Body.Bytes(), &created)
	keyID := created["id"].(string)

	// Now GET it
	getReq := httptest.NewRequest(http.MethodGet, "/-/keys/"+keyID, nil)
	getReq.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(getReq, "admin-secret")
	getRec := httptest.NewRecorder()

	h.GetKey(getRec, getReq)

	if getRec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d; body: %s", getRec.Code, getRec.Body.String())
	}

	var body map[string]interface{}
	if err := json.Unmarshal(getRec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	if body["id"] != keyID {
		t.Errorf("expected id=%s, got %v", keyID, body["id"])
	}
	if body["name"] != "get-test" {
		t.Errorf("expected name=get-test, got %v", body["name"])
	}
	if body["status"] != "active" {
		t.Errorf("expected status=active, got %v", body["status"])
	}
	// GetKey should NOT expose the raw key (it encodes the APIKey struct, KeyHash is json:"-")
	if _, exists := body["key"]; exists {
		t.Error("GetKey response should not contain raw 'key' field")
	}
}

func TestGetKey_NotFound(t *testing.T) {
	h := newTestHandlers("admin-secret")

	req := httptest.NewRequest(http.MethodGet, "/-/keys/nonexistent", nil)
	req.URL.RawQuery = "key_id=nonexistent"
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.GetKey(rec, req)

	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected status 404, got %d; body: %s", rec.Code, rec.Body.String())
	}

	var body map[string]interface{}
	json.Unmarshal(rec.Body.Bytes(), &body)

	errObj, ok := body["error"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected error object, got %T", body["error"])
	}
	if errObj["code"] != "key_not_found" {
		t.Errorf("expected code=key_not_found, got %v", errObj["code"])
	}
}

func TestGetKey_MissingKeyID(t *testing.T) {
	h := newTestHandlers("admin-secret")

	req := httptest.NewRequest(http.MethodGet, "/-/keys/", nil)
	// No key_id query param
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.GetKey(rec, req)

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected status 400, got %d; body: %s", rec.Code, rec.Body.String())
	}

	var body map[string]interface{}
	json.Unmarshal(rec.Body.Bytes(), &body)

	errObj, ok := body["error"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected error object, got %T", body["error"])
	}
	if errObj["code"] != "missing_key_id" {
		t.Errorf("expected code=missing_key_id, got %v", errObj["code"])
	}
}

// --- RevokeKey Tests ---

func TestRevokeKey_Success(t *testing.T) {
	h := newTestHandlers("admin-secret")

	// Create a key first
	payload := `{"name":"revoke-me","owner":"tester"}`
	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	createReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(createReq, "admin-secret")
	createRec := httptest.NewRecorder()
	h.CreateKey(createRec, createReq)

	var created map[string]interface{}
	json.Unmarshal(createRec.Body.Bytes(), &created)
	keyID := created["id"].(string)

	// Revoke it
	revokeReq := httptest.NewRequest(http.MethodDelete, "/-/keys/"+keyID, nil)
	revokeReq.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(revokeReq, "admin-secret")
	revokeRec := httptest.NewRecorder()

	h.RevokeKey(revokeRec, revokeReq)

	if revokeRec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d; body: %s", revokeRec.Code, revokeRec.Body.String())
	}

	var body map[string]interface{}
	if err := json.Unmarshal(revokeRec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}
	if body["status"] != "revoked" {
		t.Errorf("expected status=revoked, got %v", body["status"])
	}

	// Verify key is now revoked via GetKey
	getReq := httptest.NewRequest(http.MethodGet, "/-/keys/"+keyID, nil)
	getReq.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(getReq, "admin-secret")
	getRec := httptest.NewRecorder()
	h.GetKey(getRec, getReq)

	var getBody map[string]interface{}
	json.Unmarshal(getRec.Body.Bytes(), &getBody)
	if getBody["status"] != "revoked" {
		t.Errorf("expected key status=revoked after revocation, got %v", getBody["status"])
	}
}

func TestRevokeKey_NotFound(t *testing.T) {
	h := newTestHandlers("admin-secret")

	req := httptest.NewRequest(http.MethodDelete, "/-/keys/nonexistent", nil)
	req.URL.RawQuery = "key_id=nonexistent"
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.RevokeKey(rec, req)

	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected status 404, got %d; body: %s", rec.Code, rec.Body.String())
	}
}

// --- UpdateKey Tests ---

func TestUpdateKey_Success(t *testing.T) {
	h := newTestHandlers("admin-secret")

	// Create a key first
	payload := `{"name":"original-name","owner":"original-owner"}`
	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	createReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(createReq, "admin-secret")
	createRec := httptest.NewRecorder()
	h.CreateKey(createRec, createReq)

	var created map[string]interface{}
	json.Unmarshal(createRec.Body.Bytes(), &created)
	keyID := created["id"].(string)

	// Update the name and add models
	updatePayload := `{"name":"updated-name","models":["gpt-4","claude-3"],"metadata":{"team":"backend"}}`
	updateReq := httptest.NewRequest(http.MethodPut, "/-/keys/"+keyID, strings.NewReader(updatePayload))
	updateReq.URL.RawQuery = "key_id=" + keyID
	updateReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(updateReq, "admin-secret")
	updateRec := httptest.NewRecorder()

	h.UpdateKey(updateRec, updateReq)

	if updateRec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d; body: %s", updateRec.Code, updateRec.Body.String())
	}

	var body map[string]interface{}
	if err := json.Unmarshal(updateRec.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response: %v", err)
	}

	if body["name"] != "updated-name" {
		t.Errorf("expected name=updated-name, got %v", body["name"])
	}
	// Owner should remain unchanged since we didn't send it
	if body["owner"] != "original-owner" {
		t.Errorf("expected owner=original-owner (unchanged), got %v", body["owner"])
	}

	// Check models were updated
	models, ok := body["allowed_models"].([]interface{})
	if !ok {
		t.Fatalf("expected allowed_models to be array, got %T", body["allowed_models"])
	}
	if len(models) != 2 {
		t.Errorf("expected 2 models, got %d", len(models))
	}

	// Verify via GetKey
	getReq := httptest.NewRequest(http.MethodGet, "/-/keys/"+keyID, nil)
	getReq.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(getReq, "admin-secret")
	getRec := httptest.NewRecorder()
	h.GetKey(getRec, getReq)

	var getBody map[string]interface{}
	json.Unmarshal(getRec.Body.Bytes(), &getBody)
	if getBody["name"] != "updated-name" {
		t.Errorf("GetKey after update: expected name=updated-name, got %v", getBody["name"])
	}

	// Check metadata
	meta, ok := getBody["metadata"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected metadata to be a map, got %T", getBody["metadata"])
	}
	if meta["team"] != "backend" {
		t.Errorf("expected metadata.team=backend, got %v", meta["team"])
	}
}

func TestUpdateKey_NotFound(t *testing.T) {
	h := newTestHandlers("admin-secret")

	payload := `{"name":"updated"}`
	req := httptest.NewRequest(http.MethodPut, "/-/keys/nonexistent", strings.NewReader(payload))
	req.URL.RawQuery = "key_id=nonexistent"
	req.Header.Set("Content-Type", "application/json")
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.UpdateKey(rec, req)

	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected status 404, got %d; body: %s", rec.Code, rec.Body.String())
	}
}

// --- CreateAndAuthenticate Test ---

func TestCreateAndAuthenticate(t *testing.T) {
	cfg := config.AuthConfig{Keys: []config.AuthKeyConfig{}}
	ks := auth.NewKeyStore(cfg)
	h := NewKeyHandlers(ks, testAdminBearerCheck("admin-secret"))

	// Create a key via the handler
	payload := `{"name":"auth-test","owner":"tester","models":["gpt-4"]}`
	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(payload))
	createReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(createReq, "admin-secret")
	createRec := httptest.NewRecorder()

	h.CreateKey(createRec, createReq)

	if createRec.Code != http.StatusCreated {
		t.Fatalf("create failed: %d %s", createRec.Code, createRec.Body.String())
	}

	var created map[string]interface{}
	json.Unmarshal(createRec.Body.Bytes(), &created)

	rawKey := created["key"].(string)
	keyID := created["id"].(string)

	// The raw key should start with sk-agentcc-
	if !strings.HasPrefix(rawKey, "sk-agentcc-") {
		t.Fatalf("expected raw key to start with sk-agentcc-, got %q", rawKey)
	}

	// Authenticate using the raw key against the keystore directly
	authenticatedKey := ks.Authenticate(rawKey)
	if authenticatedKey == nil {
		t.Fatal("expected Authenticate to return the key, got nil")
	}
	if authenticatedKey.ID != keyID {
		t.Errorf("expected authenticated key ID=%s, got %s", keyID, authenticatedKey.ID)
	}
	if authenticatedKey.Name != "auth-test" {
		t.Errorf("expected name=auth-test, got %s", authenticatedKey.Name)
	}
	if !authenticatedKey.IsActive() {
		t.Error("expected key to be active")
	}
	if !authenticatedKey.CanAccessModel("gpt-4") {
		t.Error("expected key to have access to gpt-4")
	}
	if authenticatedKey.CanAccessModel("claude-3") {
		t.Error("expected key to NOT have access to claude-3")
	}

	// A wrong key should not authenticate
	wrongKey := ks.Authenticate("sk-agentcc-wrong")
	if wrongKey != nil {
		t.Error("expected wrong key to return nil")
	}
}

// --- ImportKeys Tests ---

func TestImportKeys_RestoresKeysByHash(t *testing.T) {
	h := newTestHandlersWithKeys("admin-secret", []config.AuthKeyConfig{
		{Name: "config-key", Key: "sk-agentcc-config"},
	})

	body := `{"keys":[
		{"id":"key_7","name":"restored","key_hash":"` + auth.HashKey("sk-agentcc-restored") + `","key_prefix":"sk-agentcc-r...","metadata":{"org_id":"org-1"},"expires_at":"2099-01-02T03:04:05.123456+00:00"},
		{"id":"key_8","name":"already-here","key_hash":"` + auth.HashKey("sk-agentcc-config") + `"}
	]}`
	req := httptest.NewRequest(http.MethodPost, "/-/keys/sync", strings.NewReader(body))
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.ImportKeys(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
	}
	var resp map[string]int
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if resp["received"] != 2 || resp["loaded"] != 1 {
		t.Errorf("response = %v, want received=2 loaded=1", resp)
	}

	k := h.keyStore.Authenticate("sk-agentcc-restored")
	if k == nil || k.ID != "key_7" || k.Metadata["org_id"] != "org-1" || k.KeyPrefix != "sk-agentcc-r..." {
		t.Fatalf("restored key = %+v, want key_7 for org-1", k)
	}
	if want := time.Date(2099, 1, 2, 3, 4, 5, 123456000, time.UTC); k.ExpiresAt == nil || !k.ExpiresAt.Equal(want) {
		t.Errorf("ExpiresAt = %v, want %v", k.ExpiresAt, want)
	}
	if k := h.keyStore.Get("cfg_1"); k == nil || k.Name != "config-key" {
		t.Errorf("config key changed: %+v", k)
	}
}

func TestImportKeys_RejectsMalformedKeys(t *testing.T) {
	for name, body := range map[string]string{
		"missing id":   `{"keys":[{"name":"x","key_hash":"` + auth.HashKey("x") + `"}]}`,
		"raw key":      `{"keys":[{"id":"key_x","key_hash":"sk-agentcc-not-a-hash"}]}`,
		"invalid json": `{"keys":`,
		// The contract has no such field: the raw key never travels.
		"unknown field":  `{"keys":[{"id":"key_x","key_hash":"` + auth.HashKey("x") + `","key":"sk-agentcc-x"}]}`,
		"bad expires_at": `{"keys":[{"id":"key_x","key_hash":"` + auth.HashKey("x") + `","expires_at":"next week"}]}`,
	} {
		t.Run(name, func(t *testing.T) {
			h := newTestHandlers("admin-secret")
			req := httptest.NewRequest(http.MethodPost, "/-/keys/sync", strings.NewReader(body))
			setAdminAuth(req, "admin-secret")
			rec := httptest.NewRecorder()

			h.ImportKeys(rec, req)

			if rec.Code != http.StatusBadRequest {
				t.Errorf("status = %d, want 400", rec.Code)
			}
			if h.keyStore.Count() != 0 {
				t.Errorf("Count() = %d, want nothing loaded", h.keyStore.Count())
			}
		})
	}
}

func TestImportKeys_RequiresAdmin(t *testing.T) {
	h := newTestHandlers("admin-secret")
	body := `{"keys":[{"id":"key_7","key_hash":"` + auth.HashKey("sk-agentcc-x") + `"}]}`
	req := httptest.NewRequest(http.MethodPost, "/-/keys/sync", strings.NewReader(body))
	setAdminAuth(req, "wrong")
	rec := httptest.NewRecorder()

	h.ImportKeys(rec, req)

	if rec.Code != http.StatusUnauthorized {
		t.Errorf("status = %d, want 401", rec.Code)
	}
	if h.keyStore.Count() != 0 {
		t.Error("key loaded without the admin token")
	}
}

// --- Versioned notices ---

// sendKey sends method to the key handler handle, with query as the URL's
// query (key_id and sync_version, as the router hands them on) and body.
func sendKey(handle func(http.ResponseWriter, *http.Request), method, query, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, "/-/keys", strings.NewReader(body))
	req.URL.RawQuery = query
	req.Header.Set("Content-Type", "application/json")
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	handle(rec, req)
	return rec
}

// errorCode is the code of the error a handler answered with, "" for none.
func errorCode(rec *httptest.ResponseRecorder) string {
	var body map[string]any
	json.Unmarshal(rec.Body.Bytes(), &body)
	errObj, _ := body["error"].(map[string]any)
	code, _ := errObj["code"].(string)
	return code
}

// createKey creates a key through the handler at version 1 and returns its
// ID.
func createKey(t *testing.T, h *KeyHandlers, body string) string {
	t.Helper()
	rec := sendKey(h.CreateKey, http.MethodPost, "sync_version=1", body)
	if rec.Code != http.StatusCreated {
		t.Fatalf("create = %d %s, want 201", rec.Code, rec.Body.String())
	}
	var key map[string]any
	json.Unmarshal(rec.Body.Bytes(), &key)
	return key["id"].(string)
}

// publishedNotice is one broadcast a handler asked for; update is nil for a
// disable.
type publishedNotice struct {
	keyID   string
	version int64
	update  *gatewayadmin.UpdateKeyRequest
}

// recordingPublisher records the broadcasts the handlers ask for, and fails
// each one while err is set.
type recordingPublisher struct {
	mu       sync.Mutex
	err      error
	disables []publishedNotice
	updates  []publishedNotice
}

func (p *recordingPublisher) PublishDisable(_ context.Context, keyID string, version int64) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.disables = append(p.disables, publishedNotice{keyID: keyID, version: version})
	return p.err
}

func (p *recordingPublisher) PublishUpdate(_ context.Context, keyID string, version int64, update gatewayadmin.UpdateKeyRequest) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.updates = append(p.updates, publishedNotice{keyID: keyID, version: version, update: &update})
	return p.err
}

func (p *recordingPublisher) setErr(err error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.err = err
}

func (p *recordingPublisher) published() (disables, updates []publishedNotice) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return slices.Clone(p.disables), slices.Clone(p.updates)
}

// keyControlPlane serves the rows it is given as one page of the key set,
// with "versioned": true when versioned is set.
type keyControlPlane struct {
	mu        sync.Mutex
	rows      []map[string]any
	versioned bool
	url       string
}

func newKeyControlPlane(t *testing.T, versioned bool) *keyControlPlane {
	t.Helper()
	cp := &keyControlPlane{rows: []map[string]any{}, versioned: versioned}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cp.mu.Lock()
		defer cp.mu.Unlock()
		body := map[string]any{"status": true, "result": cp.rows}
		if cp.versioned {
			body["versioned"] = true
		}
		json.NewEncoder(w).Encode(body)
	}))
	t.Cleanup(srv.Close)
	cp.url = srv.URL
	return cp
}

// serve makes rows the key set the control plane serves.
func (cp *keyControlPlane) serve(rows ...map[string]any) {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	cp.rows = append([]map[string]any{}, rows...)
}

// walk runs one key walk of cp into ks.
func (cp *keyControlPlane) walk(t *testing.T, ks *auth.KeyStore) {
	t.Helper()
	if err := auth.SyncKeysFromControlPlane(context.Background(), cp.url, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
}

// keyRowAt is a key as the control plane serves it at version v; 0 leaves
// sync_version out, as a control plane that predates versions does.
func keyRowAt(id, raw string, v int64) map[string]any {
	row := map[string]any{"id": id, "name": id, "key_hash": auth.HashKey(raw)}
	if v > 0 {
		row["sync_version"] = v
	}
	return row
}

// A versioned update carries the update contract's fields and applies only
// when it is newer than the version this gateway keeps: an older one leaves
// the key as it is, and is answered with the key as kept.
func TestUpdateKey_SyncVersionKeepsTheNewerChange(t *testing.T) {
	h := newTestHandlers("admin-secret")
	keyID := createKey(t, h, `{"name":"k","metadata":{"org_id":"org-1","env":"dev"}}`)

	third := sendKey(h.UpdateKey, http.MethodPut, "key_id="+keyID+"&sync_version=3",
		`{"name":"third","owner":"","models":["o1"],"providers":[],"metadata":{"org_id":"org-1"}}`)
	older := sendKey(h.UpdateKey, http.MethodPut, "key_id="+keyID+"&sync_version=2",
		`{"name":"second","owner":"","models":["gpt-4o"],"providers":[],"metadata":{"org_id":"org-1","env":"prod"}}`)

	for name, rec := range map[string]*httptest.ResponseRecorder{"newer": third, "older": older} {
		var body map[string]any
		json.Unmarshal(rec.Body.Bytes(), &body)
		if rec.Code != http.StatusOK || body["name"] != "third" {
			t.Errorf("%s update = %d %v, want 200 with the key at version 3", name, rec.Code, body)
		}
	}
	k := h.keyStore.Get(keyID)
	if k == nil || k.Name != "third" || len(k.Metadata) != 1 || k.Metadata["org_id"] != "org-1" {
		t.Errorf("key = %+v, want version 3's fields, its metadata whole", k)
	}
}

// A versioned revoke for a key this gateway does not have yet is taken, and
// keeps the key out of an import read before it. An unversioned one for such
// a key is still not found, as before versions.
func TestRevokeKey_VersionedRevokeOfAKeyNotHeld(t *testing.T) {
	h := newTestHandlers("admin-secret")

	revoked := sendKey(h.RevokeKey, http.MethodDelete, "key_id=key_new&sync_version=2", "")
	if revoked.Code != http.StatusOK {
		t.Fatalf("versioned revoke = %d %s, want 200", revoked.Code, revoked.Body.String())
	}
	imported := sendKey(h.ImportKeys, http.MethodPost, "",
		`{"keys":[{"id":"key_new","key_hash":"`+auth.HashKey("sk-agentcc-new")+`"}]}`)
	var resp map[string]int
	json.Unmarshal(imported.Body.Bytes(), &resp)
	if imported.Code != http.StatusOK || resp["loaded"] != 0 {
		t.Errorf("import = %d %v, want 200 with nothing loaded", imported.Code, resp)
	}
	if k := h.keyStore.Authenticate("sk-agentcc-new"); k != nil {
		t.Errorf("key revoked before it loaded authenticated as %+v", k)
	}

	if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id=key_other", ""); rec.Code != http.StatusNotFound {
		t.Errorf("unversioned revoke of a key not held = %d, want 404", rec.Code)
	}
}

// A sync_version that is not a whole number is refused on every notice, and
// nothing changes.
func TestKeyNotices_RefuseAMalformedSyncVersion(t *testing.T) {
	for _, bad := range []string{"-1", "two", "1.5", ""} {
		h := newTestHandlers("admin-secret")
		key, _ := h.keyStore.Create("k", "", nil, nil, nil)
		for name, rec := range map[string]*httptest.ResponseRecorder{
			"create": sendKey(h.CreateKey, http.MethodPost, "sync_version="+bad, `{"name":"new"}`),
			"update": sendKey(h.UpdateKey, http.MethodPut, "key_id="+key.ID+"&sync_version="+bad, `{"name":"renamed"}`),
			"revoke": sendKey(h.RevokeKey, http.MethodDelete, "key_id="+key.ID+"&sync_version="+bad, ""),
		} {
			if rec.Code != http.StatusBadRequest || errorCode(rec) != "invalid_sync_version" {
				t.Errorf("%s with sync_version=%q = %d %s, want 400 invalid_sync_version", name, bad, rec.Code, rec.Body.String())
			}
		}
		if k := h.keyStore.Get(key.ID); k == nil || k.Name != "k" || k.Status != "active" || h.keyStore.Count() != 1 {
			t.Errorf("store changed by refused notices: %+v, %d keys", k, h.keyStore.Count())
		}
	}
}

// An explicit sync_version of 0 is malformed, on a notice and on a walk row.
// A notice with it is answered 400 and changes nothing. A versioned walk
// leaves out a row at 0, and one with no sync_version, while the rest of its
// set loads.
func TestExplicitZeroVersionIsRejected(t *testing.T) {
	h := newTestHandlers("admin-secret")
	keyID := createKey(t, h, `{"name":"k"}`)
	for name, rec := range map[string]*httptest.ResponseRecorder{
		"create": sendKey(h.CreateKey, http.MethodPost, "sync_version=0", `{"name":"new"}`),
		"update": sendKey(h.UpdateKey, http.MethodPut, "key_id="+keyID+"&sync_version=0", `{"name":"renamed"}`),
		"revoke": sendKey(h.RevokeKey, http.MethodDelete, "key_id="+keyID+"&sync_version=0", ""),
	} {
		if rec.Code != http.StatusBadRequest || errorCode(rec) != "invalid_sync_version" {
			t.Errorf("%s with sync_version=0 = %d %s, want 400 invalid_sync_version", name, rec.Code, rec.Body.String())
		}
	}
	if k := h.keyStore.Get(keyID); k == nil || k.Name != "k" || k.Status != "active" || h.keyStore.Count() != 1 {
		t.Errorf("store changed by refused notices: %+v, %d keys", k, h.keyStore.Count())
	}

	ks := auth.NewKeyStore(config.AuthConfig{})
	cp := newKeyControlPlane(t, true)
	zero := keyRowAt("key_zero", "sk-agentcc-zero", 0)
	zero["sync_version"] = 0
	cp.serve(keyRowAt("key_ok", "sk-agentcc-ok", 1), zero, keyRowAt("key_none", "sk-agentcc-none", 0))
	cp.walk(t, ks)

	if ks.Authenticate("sk-agentcc-ok") == nil {
		t.Error("the row at version 1 did not load")
	}
	if k := ks.Lookup("sk-agentcc-zero"); k != nil {
		t.Errorf("a row at sync_version 0 loaded as %+v, want it left out", k)
	}
	if k := ks.Lookup("sk-agentcc-none"); k != nil {
		t.Errorf("a versioned row with no sync_version loaded as %+v, want it left out", k)
	}
}

// The revoke handler broadcasts a revoke whenever it takes it: again for a
// notice at the version it already applied, so a notice sent again after a
// broadcast that failed reaches the other replicas, and for a key this
// gateway does not have.
func TestRevokeHandlerRepublishesOnEqualVersion(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &recordingPublisher{}
	h.SetRevocationPublisher(pub)
	keyID := createKey(t, h, `{"name":"k"}`)

	for i := range 2 {
		if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id="+keyID+"&sync_version=2", ""); rec.Code != http.StatusOK {
			t.Fatalf("revoke %d = %d %s, want 200", i+1, rec.Code, rec.Body.String())
		}
	}
	if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id=key_elsewhere&sync_version=4", ""); rec.Code != http.StatusOK {
		t.Fatalf("revoke of a key not held = %d %s, want 200", rec.Code, rec.Body.String())
	}

	disables, _ := pub.published()
	want := []publishedNotice{{keyID: keyID, version: 2}, {keyID: keyID, version: 2}, {keyID: "key_elsewhere", version: 4}}
	if !slices.Equal(disables, want) {
		t.Errorf("disables broadcast = %+v, want %+v", disables, want)
	}
}

// With a publisher set, a versioned revoke whose broadcast fails is answered
// 503, though it applied here; sent again, it is broadcast again and answered
// 200. An unversioned revoke answers 200 as before versions.
func TestRevokeHandlerAnswers503WhenPublishFails(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &recordingPublisher{}
	h.SetRevocationPublisher(pub)
	keyID := createKey(t, h, `{"name":"k"}`)
	pub.setErr(errors.New("broker unavailable"))

	rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id="+keyID+"&sync_version=2", "")
	if rec.Code != http.StatusServiceUnavailable || errorCode(rec) != "key_broadcast_failed" {
		t.Fatalf("revoke with a failed broadcast = %d %s, want 503 key_broadcast_failed", rec.Code, rec.Body.String())
	}
	if k := h.keyStore.Get(keyID); k == nil || k.Status != "revoked" {
		t.Errorf("key = %+v, want it revoked here though the broadcast failed", k)
	}

	pub.setErr(nil)
	if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id="+keyID+"&sync_version=2", ""); rec.Code != http.StatusOK {
		t.Fatalf("revoke sent again = %d %s, want 200", rec.Code, rec.Body.String())
	}
	disables, _ := pub.published()
	if len(disables) != 2 || disables[1] != (publishedNotice{keyID: keyID, version: 2}) {
		t.Errorf("disables broadcast = %+v, want the revoke at 2 broadcast again", disables)
	}

	other := createKey(t, h, `{"name":"other"}`)
	pub.setErr(errors.New("broker unavailable"))
	if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id="+other, ""); rec.Code != http.StatusOK {
		t.Errorf("unversioned revoke with a failed broadcast = %d, want 200 as before versions", rec.Code)
	}
}

// A versioned update is broadcast with the notice's fields whatever it
// changed here: when it applies, when its version is the one this gateway
// already keeps, and for a key this gateway does not have, which is answered
// 200 pending. An unversioned update is not broadcast, as before versions.
func TestUpdateHandlerPublishesOnNoopAndUnheld(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &recordingPublisher{}
	h.SetRevocationPublisher(pub)
	keyID := createKey(t, h, `{"name":"k","models":["gpt-4o","o1"]}`)
	body := `{"name":"k2","owner":"","models":["o1"],"providers":[],"metadata":{"org_id":"org-1"}}`

	for i := range 2 {
		if rec := sendKey(h.UpdateKey, http.MethodPut, "key_id="+keyID+"&sync_version=2", body); rec.Code != http.StatusOK {
			t.Fatalf("update %d = %d %s, want 200", i+1, rec.Code, rec.Body.String())
		}
	}
	rec := sendKey(h.UpdateKey, http.MethodPut, "key_id=key_elsewhere&sync_version=3", body)
	var pending map[string]string
	json.Unmarshal(rec.Body.Bytes(), &pending)
	if rec.Code != http.StatusOK || pending["id"] != "key_elsewhere" || pending["status"] != "pending" {
		t.Errorf("update of a key not held = %d %s, want 200 {id, status: pending}", rec.Code, rec.Body.String())
	}
	if rec := sendKey(h.UpdateKey, http.MethodPut, "key_id="+keyID, `{"name":"k3"}`); rec.Code != http.StatusOK {
		t.Errorf("unversioned update = %d %s, want 200", rec.Code, rec.Body.String())
	}

	_, updates := pub.published()
	if len(updates) != 3 {
		t.Fatalf("updates broadcast = %+v, want 3 (applied, equal version, not held)", updates)
	}
	for i, want := range []publishedNotice{{keyID: keyID, version: 2}, {keyID: keyID, version: 2}, {keyID: "key_elsewhere", version: 3}} {
		got := updates[i]
		u := got.update
		if got.keyID != want.keyID || got.version != want.version || u == nil || u.Name == nil || *u.Name != "k2" ||
			!slices.Equal(u.Models, []string{"o1"}) || u.Providers == nil || len(u.Providers) != 0 ||
			len(u.Metadata) != 1 || u.Metadata["org_id"] != "org-1" {
			t.Errorf("update broadcast %d = %+v (%+v), want %s at %d with the notice's fields", i, got, u, want.keyID, want.version)
		}
	}
}

// With a publisher set, a versioned update whose broadcast fails is answered
// 503, for a key this gateway does not have as well; sent again, it is
// answered 200.
func TestUpdateHandlerAnswers503WhenPublishFails(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &recordingPublisher{}
	h.SetRevocationPublisher(pub)
	keyID := createKey(t, h, `{"name":"k"}`)
	body := `{"name":"k2","owner":"","models":["o1"],"providers":[],"metadata":{"org_id":"org-1"}}`
	pub.setErr(errors.New("broker unavailable"))

	for _, query := range []string{"key_id=" + keyID + "&sync_version=2", "key_id=key_elsewhere&sync_version=3"} {
		if rec := sendKey(h.UpdateKey, http.MethodPut, query, body); rec.Code != http.StatusServiceUnavailable || errorCode(rec) != "key_broadcast_failed" {
			t.Errorf("update %s with a failed broadcast = %d %s, want 503 key_broadcast_failed", query, rec.Code, rec.Body.String())
		}
	}
	if k := h.keyStore.Get(keyID); k == nil || k.Name != "k2" {
		t.Errorf("key = %+v, want the update applied here though the broadcast failed", k)
	}

	pub.setErr(nil)
	for _, query := range []string{"key_id=" + keyID + "&sync_version=2", "key_id=key_elsewhere&sync_version=3"} {
		if rec := sendKey(h.UpdateKey, http.MethodPut, query, body); rec.Code != http.StatusOK {
			t.Errorf("update %s sent again = %d %s, want 200", query, rec.Code, rec.Body.String())
		}
	}
}

// The update notice carries only the update contract's fields, so a control
// plane edit of key_hash or expires_at reaches this gateway as a notice at the
// new version and then as the walk row at that version. The row loads, though
// its version is the one the notice already applied.
func TestEqualVersionWalkRowCompletesAnUpdate(t *testing.T) {
	notice := `{"name":"key_x","owner":"","models":[],"providers":[],"metadata":{}}`

	t.Run("key_hash edit", func(t *testing.T) {
		h := newTestHandlers("admin-secret")
		cp := newKeyControlPlane(t, true)
		cp.serve(keyRowAt("key_x", "sk-agentcc-first", 1))
		cp.walk(t, h.keyStore)
		if h.keyStore.Authenticate("sk-agentcc-first") == nil {
			t.Fatal("the key did not load at version 1")
		}

		if rec := sendKey(h.UpdateKey, http.MethodPut, "key_id=key_x&sync_version=2", notice); rec.Code != http.StatusOK {
			t.Fatalf("update notice at 2 = %d %s, want 200", rec.Code, rec.Body.String())
		}
		cp.serve(keyRowAt("key_x", "sk-agentcc-second", 2))
		cp.walk(t, h.keyStore)

		if k := h.keyStore.Authenticate("sk-agentcc-second"); k == nil || k.ID != "key_x" {
			t.Errorf("new hash authenticated as %+v, want key_x", k)
		}
		if k := h.keyStore.Authenticate("sk-agentcc-first"); k != nil {
			t.Errorf("old hash still authenticated as %+v", k)
		}
	})

	t.Run("expiry extended", func(t *testing.T) {
		h := newTestHandlers("admin-secret")
		cp := newKeyControlPlane(t, true)
		expired := keyRowAt("key_x", "sk-agentcc-x", 1)
		expired["expires_at"] = time.Now().Add(-time.Hour).UTC().Format(time.RFC3339)
		cp.serve(expired)
		cp.walk(t, h.keyStore)
		if k := h.keyStore.Authenticate("sk-agentcc-x"); k != nil {
			t.Fatalf("expired key authenticated as %+v", k)
		}

		if rec := sendKey(h.UpdateKey, http.MethodPut, "key_id=key_x&sync_version=2", notice); rec.Code != http.StatusOK {
			t.Fatalf("update notice at 2 = %d %s, want 200", rec.Code, rec.Body.String())
		}
		extended := keyRowAt("key_x", "sk-agentcc-x", 2)
		extended["expires_at"] = time.Now().Add(time.Hour).UTC().Format(time.RFC3339)
		cp.serve(extended)
		cp.walk(t, h.keyStore)

		if h.keyStore.Authenticate("sk-agentcc-x") == nil {
			t.Error("key whose expiry was extended at 2 did not authenticate after the row at 2")
		}
	})
}

// Against a control plane that predates versions (no flag, no sync_version)
// the gateway behaves as before versions: the walk loads its set, an update or
// a revoke for a key it does not have is not found, an empty walk changes
// nothing, and a walk that serves a revoked key active loads it again.
func TestLegacyControlPlaneKeepsDevBehaviour(t *testing.T) {
	h := newTestHandlers("admin-secret")
	cp := newKeyControlPlane(t, false)
	cp.serve(keyRowAt("key_a", "sk-agentcc-a", 0))
	cp.walk(t, h.keyStore)
	if h.keyStore.Authenticate("sk-agentcc-a") == nil {
		t.Fatal("the legacy walk did not load key_a")
	}

	if rec := sendKey(h.UpdateKey, http.MethodPut, "key_id=key_absent", `{"name":"x"}`); rec.Code != http.StatusNotFound || errorCode(rec) != "key_not_found" {
		t.Errorf("unversioned update of a key not held = %d %s, want 404 key_not_found", rec.Code, rec.Body.String())
	}
	if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id=key_absent", ""); rec.Code != http.StatusNotFound {
		t.Errorf("unversioned revoke of a key not held = %d, want 404", rec.Code)
	}

	cp.serve()
	cp.walk(t, h.keyStore)
	if h.keyStore.Authenticate("sk-agentcc-a") == nil {
		t.Error("an empty legacy walk dropped key_a")
	}

	if rec := sendKey(h.RevokeKey, http.MethodDelete, "key_id=key_a", ""); rec.Code != http.StatusOK {
		t.Fatalf("unversioned revoke = %d, want 200", rec.Code)
	}
	cp.serve(keyRowAt("key_a", "sk-agentcc-a", 0))
	cp.walk(t, h.keyStore)
	if h.keyStore.Authenticate("sk-agentcc-a") == nil {
		t.Error("a legacy walk serving the revoked key active did not load it, as before versions")
	}
}
