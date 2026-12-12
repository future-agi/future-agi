package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
)

const expiryAdminToken = "admin-secret"

// createKeyWith posts body to POST /-/keys.
func createKeyWith(t *testing.T, h *KeyHandlers, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	setAdminAuth(req, expiryAdminToken)
	rec := httptest.NewRecorder()
	h.CreateKey(rec, req)
	return rec
}

// createdKey reads a 201 from POST /-/keys: the key's id, its raw value and
// the whole body.
func createdKey(t *testing.T, rec *httptest.ResponseRecorder) (string, string, map[string]interface{}) {
	t.Helper()
	if rec.Code != http.StatusCreated {
		t.Fatalf("create: status %d, want 201; body: %s", rec.Code, rec.Body.String())
	}
	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("create: decode: %v", err)
	}
	id, _ := body["id"].(string)
	rawKey, _ := body["key"].(string)
	if id == "" || rawKey == "" {
		t.Fatalf("create: no id or key in %v", body)
	}
	return id, rawKey, body
}

// getKeyBody is the body of GET /-/keys/{id}.
func getKeyBody(t *testing.T, h *KeyHandlers, id string) map[string]interface{} {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/-/keys/"+id, nil)
	req.URL.RawQuery = "key_id=" + id
	setAdminAuth(req, expiryAdminToken)
	rec := httptest.NewRecorder()
	h.GetKey(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("get %s: status %d; body: %s", id, rec.Code, rec.Body.String())
	}
	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("get %s: decode: %v", id, err)
	}
	return body
}

// listedKey is the entry for id in GET /-/keys.
func listedKey(t *testing.T, h *KeyHandlers, id string) map[string]interface{} {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	setAdminAuth(req, expiryAdminToken)
	rec := httptest.NewRecorder()
	h.ListKeys(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("list: status %d; body: %s", rec.Code, rec.Body.String())
	}
	var body struct {
		Data []map[string]interface{} `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("list: decode: %v", err)
	}
	for _, entry := range body.Data {
		if entry["id"] == id {
			return entry
		}
	}
	t.Fatalf("list: no entry for %s in %s", id, rec.Body.String())
	return nil
}

// expiresAtOf is body's expires_at, which must be an RFC 3339 timestamp.
func expiresAtOf(t *testing.T, body map[string]interface{}, what string) time.Time {
	t.Helper()
	s, ok := body["expires_at"].(string)
	if !ok {
		t.Fatalf("%s: expires_at = %v, want a timestamp", what, body["expires_at"])
	}
	at, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		t.Fatalf("%s: expires_at %q: %v", what, s, err)
	}
	return at
}

// A key created with expires_at carries it: the store holds it, and the
// create, get and list answers show it. A key created without one has none,
// shows none and authenticates as before.
func TestCreateKey_ExpiresAtIsStoredAndShown(t *testing.T) {
	h := newTestHandlers(expiryAdminToken)
	want := time.Now().Add(time.Hour).UTC().Truncate(time.Second)

	id, rawKey, created := createKeyFields(t, h, `{"name":"expiring","expires_at":"`+want.Format(time.RFC3339)+`"}`)
	for what, body := range map[string]map[string]interface{}{
		"create": created,
		"get":    getKeyBody(t, h, id),
		"list":   listedKey(t, h, id),
	} {
		if got := expiresAtOf(t, body, what); !got.Equal(want) {
			t.Errorf("%s: expires_at %v, want %v", what, got, want)
		}
	}
	if k := h.keyStore.Snapshot(h.keyStore.Get(id)); k == nil || k.ExpiresAt == nil || !k.ExpiresAt.Equal(want) {
		t.Fatalf("stored key %+v, want ExpiresAt %v", k, want)
	}
	if h.keyStore.Authenticate(rawKey) == nil {
		t.Fatal("a key before its expiry did not authenticate")
	}

	plainID, plainKey, plainCreated := createKeyFields(t, h, `{"name":"plain"}`)
	for what, body := range map[string]map[string]interface{}{
		"create": plainCreated,
		"get":    getKeyBody(t, h, plainID),
		"list":   listedKey(t, h, plainID),
	} {
		if v, set := body["expires_at"]; set {
			t.Errorf("%s: a key created without expires_at shows expires_at %v", what, v)
		}
	}
	if k := h.keyStore.Snapshot(h.keyStore.Get(plainID)); k == nil || k.ExpiresAt != nil {
		t.Fatalf("stored key %+v, want no ExpiresAt", k)
	}
	if h.keyStore.Authenticate(plainKey) == nil {
		t.Fatal("a key without an expiry did not authenticate")
	}
}

// createKeyFields creates a key from body and reads the 201.
func createKeyFields(t *testing.T, h *KeyHandlers, body string) (string, string, map[string]interface{}) {
	t.Helper()
	return createdKey(t, createKeyWith(t, h, body))
}

// An expires_at that is already past, or that is not an RFC 3339 timestamp,
// is refused with 400 invalid_expires_at, and no key is made.
func TestCreateKey_RefusesUnusableExpiresAt(t *testing.T) {
	for name, value := range map[string]string{
		"in the past":     time.Now().Add(-time.Minute).UTC().Format(time.RFC3339),
		"not a timestamp": "next week",
		"a date only":     "2099-01-02",
		"no zone":         "2099-01-02T03:04:05",
		"empty":           "",
	} {
		t.Run(name, func(t *testing.T) {
			h := newTestHandlers(expiryAdminToken)
			rec := createKeyWith(t, h, `{"name":"refused","expires_at":"`+value+`"}`)
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("status %d, want 400; body: %s", rec.Code, rec.Body.String())
			}
			var body struct {
				Error struct {
					Code string `json:"code"`
				} `json:"error"`
			}
			if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || body.Error.Code != "invalid_expires_at" {
				t.Fatalf("error code %q (%v), want invalid_expires_at; body: %s", body.Error.Code, err, rec.Body.String())
			}
			if n := h.keyStore.Count(); n != 0 {
				t.Fatalf("Count() = %d after a refused create, want 0", n)
			}
		})
	}
}

// Once its expires_at passes, a key the admin API created gets exactly the
// key gate's answer for an unknown gateway key: status, challenge and body.
func TestCreateKey_ExpiredKeyAnsweredAsUnknownKey(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{})
	h := NewKeyHandlers(ks, expiryAdminToken)
	expiresAt := time.Now().Add(2 * time.Second)
	_, rawKey, _ := createKeyFields(t, h, `{"name":"short-lived","expires_at":"`+expiresAt.Format(time.RFC3339Nano)+`"}`)

	gate := middleware.KeyAuth(ks, true, nil)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	call := func(key string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+key)
		rec := httptest.NewRecorder()
		gate.ServeHTTP(rec, req)
		return rec
	}

	if rec := call(rawKey); rec.Code != http.StatusOK {
		t.Fatalf("before its expiry the key got %d, want 200; body: %s", rec.Code, rec.Body.String())
	}
	time.Sleep(time.Until(expiresAt) + 100*time.Millisecond)

	expired := call(rawKey)
	unknown := call("sk-agentcc-" + strings.Repeat("0", 48))
	if expired.Code != http.StatusUnauthorized {
		t.Fatalf("after its expiry the key got %d, want 401; body: %s", expired.Code, expired.Body.String())
	}
	if expired.Code != unknown.Code ||
		expired.Header().Get("WWW-Authenticate") != unknown.Header().Get("WWW-Authenticate") ||
		expired.Body.String() != unknown.Body.String() {
		t.Fatalf("expired key: %d %q %s\nunknown key: %d %q %s\nwant the same answer",
			expired.Code, expired.Header().Get("WWW-Authenticate"), expired.Body.String(),
			unknown.Code, unknown.Header().Get("WWW-Authenticate"), unknown.Body.String())
	}
}

// A key sync that lists a created key with no expiry, or with a later one,
// keeps the expiry the create set; an earlier one applies.
func TestKeySync_KeepsTheExpiryCreateSet(t *testing.T) {
	h := newTestHandlers(expiryAdminToken)
	set := time.Now().Add(time.Hour).UTC().Truncate(time.Second)
	id, rawKey, _ := createKeyFields(t, h, `{"name":"expiring","expires_at":"`+set.Format(time.RFC3339)+`"}`)
	hash := auth.HashKey(rawKey)

	expiry := func(what string) time.Time {
		t.Helper()
		k := h.keyStore.Snapshot(h.keyStore.Get(id))
		if k == nil || k.ExpiresAt == nil {
			t.Fatalf("%s: key %+v has no expiry", what, k)
		}
		return *k.ExpiresAt
	}

	h.keyStore.SyncFromHashes([]auth.SyncedKey{{ID: id, Name: "expiring", KeyHash: hash}})
	if got := expiry("listed with no expiry"); !got.Equal(set) {
		t.Fatalf("listed with no expiry: ExpiresAt %v, want %v", got, set)
	}

	later := set.Add(time.Hour)
	h.keyStore.SyncFromHashes([]auth.SyncedKey{{ID: id, Name: "expiring", KeyHash: hash, ExpiresAt: &later}})
	if got := expiry("listed with a later expiry"); !got.Equal(set) {
		t.Fatalf("listed with a later expiry: ExpiresAt %v, want %v", got, set)
	}

	earlier := set.Add(-30 * time.Minute)
	h.keyStore.SyncFromHashes([]auth.SyncedKey{{ID: id, Name: "expiring", KeyHash: hash, ExpiresAt: &earlier}})
	if got := expiry("listed with an earlier expiry"); !got.Equal(earlier) {
		t.Fatalf("listed with an earlier expiry: ExpiresAt %v, want %v", got, earlier)
	}

	h.keyStore.SyncFromHashes([]auth.SyncedKey{{ID: id, Name: "expiring", KeyHash: hash}})
	if got := expiry("listed again with no expiry"); got.After(set) {
		t.Fatalf("listed again with no expiry: ExpiresAt %v, after the %v create set", got, set)
	}
	if h.keyStore.Authenticate(rawKey) == nil {
		t.Fatal("the synced key did not authenticate before its expiry")
	}
}

// A key pushed to POST /-/keys/sync with expires_at shows it on get and list.
func TestImportKeys_ExpiresAtShownByGetAndList(t *testing.T) {
	h := newTestHandlers(expiryAdminToken)
	body := `{"keys":[{"id":"key_9","name":"restored","key_hash":"` +
		auth.HashKey("sk-agentcc-restored-expiring") + `","expires_at":"2099-01-02T03:04:05Z"}]}`
	req := httptest.NewRequest(http.MethodPost, "/-/keys/sync", strings.NewReader(body))
	setAdminAuth(req, expiryAdminToken)
	rec := httptest.NewRecorder()
	h.ImportKeys(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("import: status %d; body: %s", rec.Code, rec.Body.String())
	}

	want := time.Date(2099, 1, 2, 3, 4, 5, 0, time.UTC)
	for what, got := range map[string]map[string]interface{}{
		"get":  getKeyBody(t, h, "key_9"),
		"list": listedKey(t, h, "key_9"),
	} {
		if at := expiresAtOf(t, got, what); !at.Equal(want) {
			t.Errorf("%s: expires_at %v, want %v", what, at, want)
		}
	}
}
