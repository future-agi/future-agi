package middleware

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	boundOrgKey  = "sk-agentcc-bound-org-test-key"
	noOrgKey     = "sk-agentcc-no-org-test-key"
	boundOrgName = "org-bound"
)

func boundOrgChain(t *testing.T) (http.Handler, *int, *string) {
	t.Helper()
	store := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{
		{Name: "bound", Key: boundOrgKey, Metadata: map[string]string{"org_id": boundOrgName}},
		{Name: "unbound", Key: noOrgKey},
	}})
	reached := 0
	seenOrg := ""
	h := KeyAuth(store, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reached++
		id, _ := KeyIdentity(r.Context())
		seenOrg = id.OrgID
		w.WriteHeader(http.StatusNoContent)
	}))
	return h, &reached, &seenOrg
}

func billedOrgRequest(path, key string, orgs ...string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(`{}`))
	r.Header.Set("Authorization", "Bearer "+key)
	for _, o := range orgs {
		r.Header.Add("X-Org-Id", o)
	}
	return r
}

// every route that bills is gated by the key middleware
var billedPaths = []string{"/v1/chat/completions", "/v1/messages", "/v1/completions", "/v1/embeddings", "/v1/search", "/mcp"}

func assertOrgMismatch(t *testing.T, w *httptest.ResponseRecorder, reached int, path ...string) {
	t.Helper()
	if w.Code != http.StatusForbidden || reached != 0 {
		t.Fatalf("status %d, handler reached %d times; want 403 and 0", w.Code, reached)
	}
	if w.Header().Get(models.HeaderDispatched) != "false" {
		t.Fatalf("%s = %q, want false", models.HeaderDispatched, w.Header().Get(models.HeaderDispatched))
	}
	// The Anthropic-shaped /v1/messages error has a type, not a code.
	want := CodeOrgMismatch
	if len(path) > 0 && path[0] == "/v1/messages" {
		want = "permission_error"
	}
	if !strings.Contains(w.Body.String(), want) {
		t.Fatalf("body %s has no %s", w.Body, want)
	}
	var body map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &body)
	if strings.Contains(w.Body.String(), boundOrgName) || strings.Contains(w.Body.String(), "org-other") {
		t.Fatalf("refusal names an org: %s", w.Body)
	}
}

func TestOrgHeaderMismatchRefusedOnEveryBilledRoute(t *testing.T) {
	for _, path := range billedPaths {
		t.Run(path, func(t *testing.T) {
			h, reached, _ := boundOrgChain(t)
			w := httptest.NewRecorder()
			h.ServeHTTP(w, billedOrgRequest(path, boundOrgKey, "org-other"))
			assertOrgMismatch(t, w, *reached, path)
		})
	}
}

func TestOrgHeaderRepeatedWithOneMismatchRefused(t *testing.T) {
	for _, orgs := range [][]string{{boundOrgName, "org-other"}, {"org-other", boundOrgName}} {
		h, reached, _ := boundOrgChain(t)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, billedOrgRequest("/v1/chat/completions", boundOrgKey, orgs...))
		assertOrgMismatch(t, w, *reached)
	}
}

func TestOrgHeaderAnyCaseMismatchRefused(t *testing.T) {
	for _, name := range []string{"x-org-id", "X-ORG-ID", "X-Org-Id"} {
		h, reached, _ := boundOrgChain(t)
		r := billedOrgRequest("/v1/chat/completions", boundOrgKey)
		r.Header.Set(name, "org-other") // Set canonicalizes, as the wire does
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		assertOrgMismatch(t, w, *reached)
	}
}

func TestOrgHeaderEqualServedAndBoundOrgSeen(t *testing.T) {
	h, reached, seen := boundOrgChain(t)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, billedOrgRequest("/v1/chat/completions", boundOrgKey, boundOrgName))
	if w.Code != http.StatusNoContent || *reached != 1 || *seen != boundOrgName {
		t.Fatalf("status %d reached %d org %q, want served for %q", w.Code, *reached, *seen, boundOrgName)
	}
}

func TestOrgHeaderAbsentServedForBoundOrg(t *testing.T) {
	h, reached, seen := boundOrgChain(t)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, billedOrgRequest("/v1/chat/completions", boundOrgKey))
	if w.Code != http.StatusNoContent || *reached != 1 || *seen != boundOrgName {
		t.Fatalf("status %d reached %d org %q, want served for %q", w.Code, *reached, *seen, boundOrgName)
	}
}

// A key with no bound org never takes an org from a header.
func TestOrgHeaderOnKeyWithoutOrgRefused(t *testing.T) {
	h, reached, _ := boundOrgChain(t)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, billedOrgRequest("/v1/chat/completions", noOrgKey, "org-other"))
	assertOrgMismatch(t, w, *reached)
}
