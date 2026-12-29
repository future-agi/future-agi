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
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A platform_sandbox key is one the platform mints for its own sandbox run
// through the admin API. It may call the gateway's own providers, which its
// org does not hold, and nothing else about it is wider than a customer key.

const (
	sandboxServedModel = "gpt-4o"  // on the gateway's own provider, and on the key's list
	sandboxOtherModel  = "gpt-4.1" // on the gateway's own provider, not on the key's list
)

// platformSandboxGateway is a gateway whose own provider ("operator") serves
// both models and whose org ("org-m") holds no provider at all.
func platformSandboxGateway(t *testing.T) *managedTestGateway {
	t.Helper()
	return newManagedTestGatewayWith(t, &tenant.OrgConfig{}, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
		p := cfg.Providers["operator"]
		p.Models = []string{sandboxServedModel, sandboxOtherModel}
		cfg.Providers["operator"] = p
	}})
}

// sandboxMintBody is Simulate's create request for one sandbox run, with the
// given key_type ("" for none) and extra top-level or metadata entries.
func sandboxMintBody(t *testing.T, keyType string, change func(body map[string]any, metadata map[string]string)) string {
	t.Helper()
	expiresAt := time.Now().Add(time.Hour).UTC().Format(time.RFC3339)
	metadata := map[string]string{
		"scope":      "simulate_sandbox",
		"run_id":     "attempt-synthetic-1",
		"ephemeral":  "true",
		"expires_at": expiresAt,
		"org_id":     "org-m",
		"user_id":    "sandbox:attempt-synthetic-1",
	}
	body := map[string]any{
		"name":       "sandbox-attempt-synthetic-1",
		"owner":      "simulate-sandbox",
		"models":     []string{sandboxServedModel},
		"expires_at": expiresAt,
	}
	if keyType != "" {
		body["key_type"] = keyType
	}
	if change != nil {
		change(body, metadata)
	}
	body["metadata"] = metadata
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func adminCreateKey(g *managedTestGateway, body string) *httptest.ResponseRecorder {
	return dxRequest(g.srv, http.MethodPost, "/-/keys", body, map[string]string{"Authorization": "Bearer " + adminToken})
}

// mintedKey creates a key through the admin API and returns its raw value.
func mintedKey(t *testing.T, g *managedTestGateway, body string) string {
	t.Helper()
	w := adminCreateKey(g, body)
	if w.Code != http.StatusCreated {
		t.Fatalf("create key: %d %s", w.Code, dxBody(w))
	}
	var created struct {
		Key string `json:"key"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil || created.Key == "" {
		t.Fatalf("create key answer: %s (%v)", dxBody(w), err)
	}
	return created.Key
}

// syncedSpoofKey loads, as the control-plane key sync does, a tenant's key
// that claims to be a sandbox key in every field a tenant could reach, and
// returns its raw value.
func syncedSpoofKey(t *testing.T, g *managedTestGateway) string {
	t.Helper()
	const raw = "sk-agentcc-tenant-spoof"
	g.srv.handlers.keyStore.LoadFromHashes([]auth.SyncedKey{{
		ID: "tenant-spoof", Name: "sandbox-spoof", Owner: "simulate-sandbox",
		KeyHash: auth.HashKey(raw), Models: []string{sandboxServedModel},
		Metadata: map[string]string{
			"org_id": "org-m", "user_id": "user-1", "scope": "simulate_sandbox", "ephemeral": "true",
			"key_type": auth.KeyTypePlatformSandbox, "type": auth.KeyTypePlatformSandbox,
		},
	}})
	return raw
}

func TestPlatformSandboxKeyReachesGatewayProviders(t *testing.T) {
	for _, tc := range []struct {
		name string
		// key returns the raw key the request is sent with.
		key          func(*testing.T, *managedTestGateway) string
		model        string
		wantStatus   int
		wantCode     string
		wantUpstream int
	}{
		{
			name: "platform_sandbox key calls a gateway-served model on its list",
			key: func(t *testing.T, g *managedTestGateway) string {
				return mintedKey(t, g, sandboxMintBody(t, auth.KeyTypePlatformSandbox, nil))
			},
			model: sandboxServedModel, wantStatus: http.StatusOK, wantUpstream: 1,
		},
		{
			name: "platform_sandbox key is refused a model off its list",
			key: func(t *testing.T, g *managedTestGateway) string {
				return mintedKey(t, g, sandboxMintBody(t, auth.KeyTypePlatformSandbox, nil))
			},
			model: sandboxOtherModel, wantStatus: http.StatusForbidden, wantCode: "model_not_permitted",
		},
		{
			name: "admin-minted key with no key_type stays on its org's providers",
			key: func(t *testing.T, g *managedTestGateway) string {
				return mintedKey(t, g, sandboxMintBody(t, "", nil))
			},
			model: sandboxServedModel, wantStatus: http.StatusForbidden, wantCode: "permission_denied",
		},
		{
			name:  "config key with no providers of its own stays on its org's providers",
			key:   func(*testing.T, *managedTestGateway) string { return managedOrgKey },
			model: sandboxServedModel, wantStatus: http.StatusForbidden, wantCode: "permission_denied",
		},
		{
			name:  "synced key claiming the sandbox scope and type stays on its org's providers",
			key:   syncedSpoofKey,
			model: sandboxServedModel, wantStatus: http.StatusForbidden, wantCode: "permission_denied",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := platformSandboxGateway(t)
			raw := tc.key(t, g)
			w := g.chat(t, chatBody(tc.model), map[string]string{"Authorization": "Bearer " + raw})
			if w.Code != tc.wantStatus {
				t.Fatalf("status = %d %s, want %d", w.Code, dxBody(w), tc.wantStatus)
			}
			if tc.wantCode != "" {
				if got := errorCode(t, w); got != tc.wantCode {
					t.Fatalf("error code = %q (%s), want %q", got, dxBody(w), tc.wantCode)
				}
			}
			if n := g.operator.calls() + g.managed.calls(); n != tc.wantUpstream {
				t.Fatalf("upstream calls = %d, want %d", n, tc.wantUpstream)
			}
		})
	}
}

// GET /v1/models agrees with the request path on the provider scope: the
// sandbox key lists the gateway-served model it can call. As for every key
// that may use the gateway's providers, the list is not cut to the key's own
// model list; the request path still refuses those.
func TestPlatformSandboxKeyListsWhatItCanCall(t *testing.T) {
	g := platformSandboxGateway(t)
	raw := mintedKey(t, g, sandboxMintBody(t, auth.KeyTypePlatformSandbox, nil))
	w := dxRequest(g.srv, http.MethodGet, "/v1/models", "", map[string]string{"Authorization": "Bearer " + raw})
	var list struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &list); err != nil || w.Code != http.StatusOK {
		t.Fatalf("GET /v1/models = %d %s (%v)", w.Code, dxBody(w), err)
	}
	var ids []string
	for _, m := range list.Data {
		ids = append(ids, m.ID)
	}
	if got := "," + strings.Join(ids, ",") + ","; !strings.Contains(got, ","+sandboxServedModel+",") {
		t.Fatalf("listed models = %q, want %q among them", got, sandboxServedModel)
	}
}

// The type is set only by an admin create that bounds the key: it names its
// models and expires within a day. No metadata entry sets it.
func TestPlatformSandboxKeyTypeIsAdminOnlyAndBounded(t *testing.T) {
	for _, tc := range []struct {
		name     string
		keyType  string
		change   func(body map[string]any, metadata map[string]string)
		wantCode string
	}{
		{"no models", auth.KeyTypePlatformSandbox, func(b map[string]any, _ map[string]string) { delete(b, "models") }, "invalid_key_type"},
		{"no expiry", auth.KeyTypePlatformSandbox, func(b map[string]any, _ map[string]string) { delete(b, "expires_at") }, "invalid_key_type"},
		{"expiry past a day", auth.KeyTypePlatformSandbox, func(b map[string]any, _ map[string]string) {
			b["expires_at"] = time.Now().Add(48 * time.Hour).UTC().Format(time.RFC3339)
		}, "invalid_key_type"},
		{"another type", "internal", nil, "invalid_key_type"},
		{"type in metadata key_type", "", func(_ map[string]any, m map[string]string) { m["key_type"] = auth.KeyTypePlatformSandbox }, "reserved_metadata"},
		{"type in metadata type", "", func(_ map[string]any, m map[string]string) { m["type"] = auth.KeyTypePlatformSandbox }, "reserved_metadata"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := platformSandboxGateway(t)
			before := g.srv.handlers.keyStore.Count()
			w := adminCreateKey(g, sandboxMintBody(t, tc.keyType, tc.change))
			if w.Code != http.StatusBadRequest || errorCode(t, w) != tc.wantCode {
				t.Fatalf("create = %d %s, want 400 %s", w.Code, dxBody(w), tc.wantCode)
			}
			if n := g.srv.handlers.keyStore.Count(); n != before {
				t.Fatalf("a refused create stored %d key(s)", n-before)
			}
		})
	}

}
