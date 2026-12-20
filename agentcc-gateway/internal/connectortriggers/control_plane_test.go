package connectortriggers

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type memoryControlPlaneIndex struct {
	mu        sync.Mutex
	orgs      map[string]struct{}
	endpoints map[string][]byte
	fail      bool
}

func newMemoryControlPlaneIndex() *memoryControlPlaneIndex {
	return &memoryControlPlaneIndex{
		orgs:      map[string]struct{}{},
		endpoints: map[string][]byte{},
	}
}

func (m *memoryControlPlaneIndex) RecordOrg(_ context.Context, org string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return errors.New("index unavailable")
	}
	m.orgs[org] = struct{}{}
	return nil
}

func (m *memoryControlPlaneIndex) ListOrgs(_ context.Context) ([]string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return nil, errors.New("index unavailable")
	}
	out := make([]string, 0, len(m.orgs))
	for org := range m.orgs {
		out = append(out, org)
	}
	sort.Strings(out)
	return out, nil
}

func (m *memoryControlPlaneIndex) PutEndpoint(_ context.Context, endpointID string, raw []byte) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return errors.New("index unavailable")
	}
	m.endpoints[endpointID] = bytes.Clone(raw)
	return nil
}

func (m *memoryControlPlaneIndex) GetEndpoint(_ context.Context, endpointID string) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return nil, errors.New("index unavailable")
	}
	return bytes.Clone(m.endpoints[endpointID]), nil
}

func controlPlaneTestCatalog() *manifest.Catalog {
	sha256Prefix := "sha256="
	ghEv := makeCitedTriggerEvent(manifest.TriggerEvent{
		Event:       "push",
		Description: "Push to repository branch.",
		Delivery:    "webhook",
		Signature:   manifest.TriggerSignature{Scheme: "hmac-sha256", Header: "X-Hub-Signature-256", Prefix: &sha256Prefix, Format: "raw"},
		Payload:     manifest.TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "github-headers"},
	}, "https://docs.github.com/en/webhooks/webhook-events-and-payloads")

	gmailEv := makeCitedTriggerEvent(manifest.TriggerEvent{
		Event:       "new_email",
		Description: "New email message arrived.",
		Delivery:    "poll",
		Signature:   manifest.TriggerSignature{Scheme: "none"},
		Payload:     manifest.TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "payload"},
	}, "https://developers.google.com/workspace/gmail/api/guides/sync")

	ghApp := &manifest.App{
		ID:     "github",
		Vendor: manifest.Vendor{Domains: []string{"github.com", "docs.github.com"}},
		Providers: []*manifest.Provider{
			{App: "github", ID: "remote-pat", Version: "1.2.0", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{ghEv}}},
		},
	}
	gmailApp := &manifest.App{
		ID:     "gmail",
		Vendor: manifest.Vendor{Domains: []string{"google.com", "developers.google.com"}},
		Providers: []*manifest.Provider{
			{App: "gmail", ID: "futureagi-rest", Version: "2.0.0", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{gmailEv}}},
		},
	}
	return &manifest.Catalog{Apps: []*manifest.App{ghApp, gmailApp}}
}

func controlPlaneFixture(t *testing.T) (*ControlPlane, *tenant.Store, *memoryControlPlaneIndex, string, string, string) {
	t.Helper()
	tenants := tenant.NewStore()
	enabled := true
	if err := tenants.Set("org-a", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gh-shared": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						CredentialID: "cred-gh-1",
						State:        "active",
						Revision:     1,
						Secret:       &tenant.MCPCredentialSecret{Type: "bearer", Value: "upstream-pat-secret-must-never-be-signing-key"},
					},
				},
				"gh-personal": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:  "per_user",
						State: "active",
					},
				},
				"gmail-shared": {
					URL:        "https://gmail.googleapis.com/mcp",
					CatalogRef: "gmail/futureagi-rest@2.0.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						Kind:         "oauth",
						CredentialID: "42",
						State:        "active",
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	if err := tenants.Set("org-b", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gh-shared": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						CredentialID: "cred-gh-orgb",
						State:        "active",
						Revision:     1,
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}

	idx := newMemoryControlPlaneIndex()
	stateKey := strings.Repeat("k", 32)
	prevStateKey := strings.Repeat("p", 32)
	adminToken := "admin-bearer-token-fixture"
	trigAdminToken := "trigger-admin-bearer-fixture"
	sum := sha256.Sum256([]byte(trigAdminToken))
	trigDigest := hex.EncodeToString(sum[:])

	now := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	cp, err := NewControlPlane(ControlPlaneOptions{
		Tenants:         tenants,
		Catalog:         controlPlaneTestCatalog(),
		Index:           idx,
		StateKeys:       []string{stateKey, prevStateKey},
		DeliveryBaseURL: "https://control-plane.example.com",
		AdminTokens:     func() []string { return []string{adminToken} },
		TriggerAdminTokenDigests: func() []string {
			return []string{trigDigest}
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewControlPlane failed: %v", err)
	}
	return cp, tenants, idx, stateKey, adminToken, trigAdminToken
}

func TestNewControlPlaneValidation(t *testing.T) {
	tenants := tenant.NewStore()
	cat := controlPlaneTestCatalog()
	idx := newMemoryControlPlaneIndex()
	key := strings.Repeat("s", 32)

	cases := []struct {
		name string
		opts ControlPlaneOptions
	}{
		{"missing tenants", ControlPlaneOptions{Catalog: cat, Index: idx, StateKeys: []string{key}}},
		{"missing catalog", ControlPlaneOptions{Tenants: tenants, Index: idx, StateKeys: []string{key}}},
		{"missing index", ControlPlaneOptions{Tenants: tenants, Catalog: cat, StateKeys: []string{key}}},
		{"empty state keys", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx}},
		{"short state key", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx, StateKeys: []string{"short"}}},
		{"http delivery url", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx, StateKeys: []string{key}, DeliveryBaseURL: "http://example.com"}},
		{"delivery url with creds", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx, StateKeys: []string{key}, DeliveryBaseURL: "https://u:p@example.com"}},
		{"delivery url with query", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx, StateKeys: []string{key}, DeliveryBaseURL: "https://example.com?a=1"}},
		{"delivery url loopback ip", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx, StateKeys: []string{key}, DeliveryBaseURL: "https://127.0.0.1"}},
		{"delivery url metadata", ControlPlaneOptions{Tenants: tenants, Catalog: cat, Index: idx, StateKeys: []string{key}, DeliveryBaseURL: "https://169.254.169.254"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := NewControlPlane(tc.opts); err == nil {
				t.Fatalf("NewControlPlane(%s) unexpectedly succeeded", tc.name)
			}
		})
	}
}

func TestControlPlaneAdminScopeEnforcesAuthTenancyAndSignedActorTokens(t *testing.T) {
	cp, tenants, _, stateKey, adminToken, trigAdminToken := controlPlaneFixture(t)
	ctx := context.Background()
	now := cp.now()

	// 1. Missing or invalid bearer token rejected.
	reqNoAuth := httptest.NewRequest(http.MethodGet, "/-/orgs/org-a/agents/agent-a/triggers", nil)
	if _, err := cp.AdminScope(ctx, reqNoAuth, "org-a", "agent-a", ""); err == nil {
		t.Fatal("AdminScope accepted unauthenticated request")
	}
	reqBadAuth := httptest.NewRequest(http.MethodGet, "/-/orgs/org-a/agents/agent-a/triggers", nil)
	reqBadAuth.Header.Set("Authorization", "Bearer wrong-token")
	if _, err := cp.AdminScope(ctx, reqBadAuth, "org-a", "agent-a", ""); err == nil {
		t.Fatal("AdminScope accepted wrong bearer token")
	}

	// 2. Unsigned public actor headers are NEVER trusted (actor remains empty).
	reqSpoof := httptest.NewRequest(http.MethodPost, "/-/orgs/org-a/agents/agent-a/triggers", nil)
	reqSpoof.Header.Set("Authorization", "Bearer "+trigAdminToken)
	reqSpoof.Header.Set("X-User-Id", "victim-user")
	reqSpoof.Header.Set("X-End-User-Id", "victim-end-user")
	reqSpoof.Header.Set("X-Actor", "victim-actor")
	reqSpoof.Header.Set("X-Test-Actor", "victim-test")
	reqSpoof.Header.Set("X-Forwarded-User", "victim-fwd")
	scope, err := cp.AdminScope(ctx, reqSpoof, "org-a", "agent-a", "")
	if err != nil {
		t.Fatalf("AdminScope with trigger-admin token failed: %v", err)
	}
	if scope.Org != "org-a" || scope.Agent != "agent-a" || scope.Actor != "" {
		t.Fatalf("AdminScope trusted unsigned public actor headers: %+v", scope)
	}

	// 3. Valid signed actor token binds actor strictly to (org, agent).
	tok, err := cp.MintActorToken("org-a", "agent-a", "user-42", now.Add(5*time.Minute))
	if err != nil {
		t.Fatalf("MintActorToken failed: %v", err)
	}
	reqSigned := httptest.NewRequest(http.MethodPost, "/-/orgs/org-a/agents/agent-a/triggers", nil)
	reqSigned.Header.Set("Authorization", "Bearer "+adminToken)
	reqSigned.Header.Set(TriggerActorTokenHeader, tok)
	scope, err = cp.AdminScope(ctx, reqSigned, "org-a", "agent-a", "")
	if err != nil || scope.Actor != "user-42" {
		t.Fatalf("AdminScope with valid signed actor token = (%+v, %v), want actor=user-42", scope, err)
	}

	// 4. Cross-org and cross-agent replay of signed actor token refused.
	if _, err := cp.AdminScope(ctx, reqSigned, "org-b", "agent-a", ""); err == nil {
		t.Fatal("AdminScope allowed cross-org actor token replay")
	}
	if _, err := cp.AdminScope(ctx, reqSigned, "org-a", "agent-other", ""); err == nil {
		t.Fatal("AdminScope allowed cross-agent actor token replay")
	}

	// 5. Expired and tampered actor tokens refused.
	expiredTok, err := MintActorToken(stateKey, "org-a", "agent-a", "user-42", now.Add(-time.Second))
	if err != nil {
		t.Fatal(err)
	}
	reqExpired := httptest.NewRequest(http.MethodGet, "/", nil)
	reqExpired.Header.Set("Authorization", "Bearer "+adminToken)
	reqExpired.Header.Set(TriggerActorTokenHeader, expiredTok)
	if _, err := cp.AdminScope(ctx, reqExpired, "org-a", "agent-a", ""); err == nil {
		t.Fatal("AdminScope accepted expired actor token")
	}

	// 6. Rotated previous state key in StateKeys[1] still verifies actor tokens.
	prevTok, err := MintActorToken(strings.Repeat("p", 32), "org-a", "agent-a", "user-rot", now.Add(5*time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	reqRot := httptest.NewRequest(http.MethodGet, "/", nil)
	reqRot.Header.Set("Authorization", "Bearer "+adminToken)
	reqRot.Header.Set(TriggerActorTokenHeader, prevTok)
	scope, err = cp.AdminScope(ctx, reqRot, "org-a", "agent-a", "")
	if err != nil || scope.Actor != "user-rot" {
		t.Fatalf("AdminScope did not verify rotated actor token: (%+v, %v)", scope, err)
	}

	// 7. Discovery route requires empty agent and active connector in org.
	reqDisc := httptest.NewRequest(http.MethodGet, "/-/orgs/org-a/connectors/gh-shared/trigger-events", nil)
	reqDisc.Header.Set("Authorization", "Bearer "+adminToken)
	if scope, err := cp.AdminScope(ctx, reqDisc, "org-a", "", "gh-shared"); err != nil || scope.Agent != "" {
		t.Fatalf("discovery AdminScope failed: (%+v, %v)", scope, err)
	}
	if _, err := cp.AdminScope(ctx, reqDisc, "org-a", "agent-a", "gh-shared"); err == nil {
		t.Fatal("discovery AdminScope allowed non-empty agent")
	}
	if _, err := cp.AdminScope(ctx, reqDisc, "org-a", "", "nonexistent"); err == nil {
		t.Fatal("discovery AdminScope allowed nonexistent connector")
	}

	// 8. Unknown org or MCP-disabled org refused.
	if _, err := cp.AdminScope(ctx, reqSpoof, "org-missing", "agent-a", ""); err == nil {
		t.Fatal("AdminScope allowed unknown org")
	}
	if err := tenants.Set("org-disabled", &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{Enabled: false}}); err != nil {
		t.Fatal(err)
	}
	if _, err := cp.AdminScope(ctx, reqSpoof, "org-disabled", "agent-a", ""); err == nil {
		t.Fatal("AdminScope allowed MCP-disabled org")
	}
}

func TestControlPlaneResolveResolveEndpointSigningKeyAndTenancy(t *testing.T) {
	cp, tenants, idx, _, _, _ := controlPlaneFixture(t)
	ctx := context.Background()

	// 1. Shared webhook connector resolves deterministically and provisions a valid base32 endpoint.
	scopeA := Scope{Org: "org-a", Agent: "agent-a"}
	b1, err := cp.Resolve(ctx, scopeA, "gh-shared", "push", "sub-1")
	if err != nil {
		t.Fatalf("Resolve gh-shared failed: %v", err)
	}
	if !b1.Active || b1.Personal || b1.Endpoint.Org != "org-a" || b1.Endpoint.ProviderID != "github" {
		t.Fatalf("unexpected binding: %+v", b1)
	}
	if !isWebhookEndpointID(b1.Endpoint.ID) {
		t.Fatalf("webhook endpoint ID %q is not strict base32 >=26 chars", b1.Endpoint.ID)
	}
	if b1.Destination != "https://control-plane.example.com/agentcc/internal/connector-triggers/deliveries/org-a/agent-a" {
		t.Fatalf("unexpected destination: %q", b1.Destination)
	}

	// Second org gets a completely distinct endpoint ID and vendor key.
	scopeB := Scope{Org: "org-b", Agent: "agent-b"}
	bB, err := cp.Resolve(ctx, scopeB, "gh-shared", "push", "sub-b")
	if err != nil {
		t.Fatalf("Resolve org-b failed: %v", err)
	}
	if bB.Endpoint.ID == b1.Endpoint.ID {
		t.Fatal("cross-org endpoint IDs collided")
	}

	// 2. ResolveEndpoint returns exact descriptor + dedicated 32-byte vendor verification key.
	ep, vendor, vendorKey, err := cp.ResolveEndpoint(ctx, b1.Endpoint.ID)
	if err != nil {
		t.Fatalf("ResolveEndpoint failed: %v", err)
	}
	if ep != b1.Endpoint {
		t.Fatalf("ResolveEndpoint ep=%+v, want %+v", ep, b1.Endpoint)
	}
	if vendor.Scheme != "hmac-sha256" || vendor.Header != "X-Hub-Signature-256" || vendor.Prefix != "sha256=" || vendor.IdentitySource != "github-headers" {
		t.Fatalf("unexpected vendor descriptor: %+v", vendor)
	}
	if len(vendorKey) != 32 {
		t.Fatalf("vendorKey len=%d, want 32", len(vendorKey))
	}
	if bytes.Contains(vendorKey, []byte("upstream-pat")) {
		t.Fatal("vendor key leaked upstream MCP credential")
	}

	// 3. Delivery SigningKey is dedicated 32-byte key distinct from vendor key and distinct across orgs.
	signKeyA, err := cp.SigningKey(ctx, b1)
	if err != nil || len(signKeyA) != 32 {
		t.Fatalf("SigningKey org-a = (len %d, %v), want 32 bytes", len(signKeyA), err)
	}
	if bytes.Equal(signKeyA, vendorKey) {
		t.Fatal("delivery signing key must be domain-separated from vendor verification key")
	}
	signKeyB, err := cp.SigningKey(ctx, bB)
	if err != nil || bytes.Equal(signKeyA, signKeyB) {
		t.Fatalf("cross-org delivery signing keys not isolated: err=%v", err)
	}

	// 4. Gmail shared OAuth poll connector produces PR #13050-compatible Endpoint.
	bGmail, err := cp.Resolve(ctx, scopeA, "gmail-shared", "new_email", "sub-gmail")
	if err != nil {
		t.Fatalf("Resolve gmail-shared failed: %v", err)
	}
	wantGmailEp := Endpoint{
		Org:         "org-a",
		Account:     "42",
		ConnectorID: "gmail-shared",
		ProviderID:  "gmail",
		ID:          "poll-gmail-42",
		KeyEpoch:    "cred-42",
		Event:       "new_email",
	}
	if bGmail.Endpoint != wantGmailEp {
		t.Fatalf("gmail poll endpoint = %+v, want %+v", bGmail.Endpoint, wantGmailEp)
	}
	// Poll endpoints must never resolve via webhook ResolveEndpoint.
	if _, _, _, err := cp.ResolveEndpoint(ctx, bGmail.Endpoint.ID); err == nil {
		t.Fatal("ResolveEndpoint accepted poll endpoint ID")
	}

	// 5. Personal (per_user) connector fails closed without verified actor and isolates per actor.
	if _, err := cp.Resolve(ctx, Scope{Org: "org-a", Agent: "agent-a"}, "gh-personal", "push", "sub-p1"); err == nil {
		t.Fatal("Resolve allowed personal connector without verified actor")
	}
	bp1, err := cp.Resolve(ctx, Scope{Org: "org-a", Agent: "agent-a", Actor: "alice"}, "gh-personal", "push", "sub-p1")
	if err != nil || !bp1.Personal || bp1.Owner != "alice" {
		t.Fatalf("Resolve personal connector for alice failed: (%+v, %v)", bp1, err)
	}
	bp2, err := cp.Resolve(ctx, Scope{Org: "org-a", Agent: "agent-a", Actor: "bob"}, "gh-personal", "push", "sub-p2")
	if err != nil || bp2.Endpoint.ID == bp1.Endpoint.ID {
		t.Fatalf("personal connectors for alice and bob did not isolate endpoints: %+v vs %+v", bp1.Endpoint, bp2.Endpoint)
	}

	// 6. Tampered Redis index record pointing org-a's endpoint ID at org-b is rejected by HMAC re-derivation.
	idx.mu.Lock()
	idx.endpoints[b1.Endpoint.ID] = []byte(`{"org":"org-b","account":"cred-gh-orgb","connector_id":"gh-shared","app_id":"github","manifest_provider_id":"remote-pat","key_epoch":"cred-cred-gh-orgb-r1","event":"push"}`)
	idx.mu.Unlock()
	if _, _, _, err := cp.ResolveEndpoint(ctx, b1.Endpoint.ID); err == nil {
		t.Fatal("ResolveEndpoint accepted tampered cross-org index record")
	}

	// Restore valid record and verify live credential rotation invalidates old endpoint immediately.
	if _, err := cp.Resolve(ctx, scopeA, "gh-shared", "push", "sub-1"); err != nil {
		t.Fatal(err)
	}
	enabled := true
	if err := tenants.Set("org-a", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gh-shared": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						CredentialID: "cred-gh-1",
						State:        "active",
						Revision:     2, // rotated epoch
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := cp.ResolveEndpoint(ctx, b1.Endpoint.ID); err == nil {
		t.Fatal("ResolveEndpoint accepted old key epoch after credential revision bump")
	}

	// 7. Organizations still includes org-a even after org-a is deleted from tenantStore!
	if err := tenants.Delete("org-a"); err != nil {
		t.Fatal(err)
	}
	if _, err := cp.SigningKey(ctx, b1); err == nil {
		t.Fatal("SigningKey signed for deleted org")
	}
	orgs, err := cp.Organizations(ctx)
	if err != nil {
		t.Fatalf("Organizations failed: %v", err)
	}
	wantOrgs := []string{"org-a", "org-b"}
	if !reflect.DeepEqual(orgs, wantOrgs) {
		t.Fatalf("Organizations = %v, want %v (must retain org-a after revocation/removal)", orgs, wantOrgs)
	}
}
