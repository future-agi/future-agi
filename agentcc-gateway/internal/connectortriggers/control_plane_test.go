package connectortriggers

import (
	"bytes"
	"context"
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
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
		Name:   "GitHub",
		Vendor: manifest.Vendor{Domains: []string{"github.com", "docs.github.com"}},
		Providers: []*manifest.Provider{
			{App: "github", ID: "remote-pat", Version: "1.2.0", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{ghEv}}},
		},
	}
	gmailApp := &manifest.App{
		ID:     "gmail",
		Name:   "Gmail",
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
	if len(vendorKey) != 64 {
		t.Fatalf("vendorKey len=%d, want the 64 characters a person can paste", len(vendorKey))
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

func TestControlPlaneInternalDeliverySigningKeyAndPerUserGmailPollIdentity(t *testing.T) {
	cat := controlPlaneTestCatalog()
	tenants := tenant.NewStore()
	enabled := true
	if err := tenants.Set("org-vec", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gmail-personal": {
					URL:        "https://gmail.googleapis.com/mcp",
					CatalogRef: "gmail/futureagi-rest@2.0.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:  "per_user",
						State: "active",
					},
				},
				"gmail-personal-rev": {
					URL:        "https://gmail.googleapis.com/mcp",
					CatalogRef: "gmail/futureagi-rest@2.0.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:     "per_user",
						State:    "active",
						Revision: 3,
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}

	const (
		goldenSecret = "synthetic-connector-trigger-channel-secret-32b"
		goldenKeyHex = "357f167725b3fd433d74e0fc2e901a93a541363d1d4581e950e9eba7e7004ef5"
		goldenSigHex = "22431a5aec071bd06e0995fd9a50ae58b8a867e80d7bf0e44063d166a2fd7375"
		goldenBody   = `{"connectorId":"gmail-personal","data":{"id":"msg-1"},"event":"new_email","occurredAt":"2026-12-19T20:00:00Z"}`
		adminTok     = "synthetic-admin-token-0123456789abcdef0123456789"
	)

	// Reject short DeliverySigningSecret and secret equal to admin token.
	if _, err := NewControlPlane(ControlPlaneOptions{
		Tenants:               tenants,
		Catalog:               cat,
		Index:                 newMemoryControlPlaneIndex(),
		StateKeys:             []string{"state-key-0123456789abcdef0123456789abcdef"},
		DeliveryBaseURL:       "https://control-plane.example.com",
		DeliverySigningSecret: "too-short",
	}); err == nil {
		t.Fatal("NewControlPlane accepted DeliverySigningSecret shorter than 32 bytes")
	}
	if _, err := NewControlPlane(ControlPlaneOptions{
		Tenants:               tenants,
		Catalog:               cat,
		Index:                 newMemoryControlPlaneIndex(),
		StateKeys:             []string{"state-key-0123456789abcdef0123456789abcdef"},
		DeliveryBaseURL:       "https://control-plane.example.com",
		DeliverySigningSecret: adminTok,
		AdminTokens:           func() []string { return []string{adminTok} },
	}); err == nil {
		t.Fatal("NewControlPlane accepted DeliverySigningSecret equal to admin token")
	}

	cp, err := NewControlPlane(ControlPlaneOptions{
		Tenants:               tenants,
		Catalog:               cat,
		Index:                 newMemoryControlPlaneIndex(),
		StateKeys:             []string{"state-key-0123456789abcdef0123456789abcdef"},
		DeliveryBaseURL:       "https://control-plane.example.com",
		DeliverySigningSecret: goldenSecret,
		AdminTokens:           func() []string { return []string{adminTok} },
	})
	if err != nil {
		t.Fatalf("NewControlPlane failed: %v", err)
	}

	ctx := context.Background()
	// 1. Per-user Gmail poll identity matches Django mcp_poll_targets.py exactly.
	bPersonal, err := cp.Resolve(ctx, Scope{Org: "org-vec", Agent: "agent-vec", Actor: "42"}, "gmail-personal", "new_email", "sub-vec")
	if err != nil {
		t.Fatalf("Resolve gmail-personal failed: %v", err)
	}
	wantEp := Endpoint{
		Org:         "org-vec",
		Account:     "user:42",
		ConnectorID: "gmail-personal",
		ProviderID:  "gmail",
		ID:          "poll-gmail-user:42",
		KeyEpoch:    "user-42",
		Event:       "new_email",
	}
	if bPersonal.Endpoint != wantEp {
		t.Fatalf("per-user Gmail endpoint = %+v, want %+v", bPersonal.Endpoint, wantEp)
	}
	bPersonalRev, err := cp.Resolve(ctx, Scope{Org: "org-vec", Agent: "agent-vec", Actor: "42"}, "gmail-personal-rev", "new_email", "sub-rev")
	if err != nil {
		t.Fatalf("Resolve gmail-personal-rev failed: %v", err)
	}
	if bPersonalRev.Endpoint.KeyEpoch != "user-42-r3" {
		t.Fatalf("per-user Gmail revision key_epoch = %q, want user-42-r3", bPersonalRev.Endpoint.KeyEpoch)
	}

	// 2. Internal delivery SigningKey & signedRequest match Python golden vector byte-for-byte.
	key, err := cp.SigningKey(ctx, bPersonal)
	if err != nil {
		t.Fatalf("SigningKey failed: %v", err)
	}
	if hex.EncodeToString(key) != goldenKeyHex {
		t.Fatalf("derived internal delivery key = %s, want %s", hex.EncodeToString(key), goldenKeyHex)
	}
	req, err := signedRequest(ctx, bPersonal.Destination, "sub-vec", "deliv-vec", []byte(goldenBody), key, time.Unix(1797710400, 0).UTC())
	if err != nil {
		t.Fatalf("signedRequest failed: %v", err)
	}
	if got := req.Header.Get("X-Omega-Trigger-Signature"); got != goldenSigHex {
		t.Fatalf("signedRequest signature = %s, want %s", got, goldenSigHex)
	}

	// 3. Combined end-to-end flow: Poller -> Service.Accept (per-user target) -> Worker -> Sender -> receiver verifying HKDF+HMAC -> 202 + runId receipt!
	store := &syncTriggerStore{rows: map[string][]byte{}}
	svc := &Service{
		Store:    store,
		Codec:    &subscriptionCodec{},
		Resolver: cp,
		Now:      func() time.Time { return time.Unix(1797710400, 0).UTC() },
	}
	sub, err := svc.Create(ctx, Scope{Org: "org-vec", Agent: "agent-vec", Actor: "42"}, []byte(`{"connectorId":"gmail-personal","event":"new_email"}`))
	if err != nil {
		t.Fatalf("Service.Create per-user Gmail trigger failed: %v", err)
	}

	// Simulated Django poll-targets payload for per-user Gmail matching mcp_poll_targets.py.
	target := PollTarget{
		Endpoint: Endpoint{
			Org:         "org-vec",
			Account:     "user:42",
			ConnectorID: "gmail-personal",
			ProviderID:  "gmail",
			ID:          "poll-gmail-user:42",
			KeyEpoch:    "user-42",
			Event:       "new_email",
		},
		Delivery:  "poll",
		CursorKey: "poll-gmail-99",
		Metadata: map[string]string{
			"server_id": "gmail-personal",
			"scope":     "user",
			"user_id":   "42",
		},
	}

	adapterCalls := 0
	poller := &Poller{
		Service: svc,
		Adapters: map[string]PollAdapter{
			"gmail/new_email": pollAdapterFunc(func(_ context.Context, got PollTarget, cursor string) (PollBatch, error) {
				adapterCalls++
				if cursor == "" {
					return PollBatch{NextCursor: "100", Seeded: true}, nil
				}
				return PollBatch{
					NextCursor: "101",
					Events: []VerifiedEvent{{
						ID:           "gmail-msg-1",
						Digest:       strings.Repeat("a", 64),
						Envelope:     []byte(goldenBody),
						StickyReplay: true,
					}},
				}, nil
			}),
		},
		Now: func() time.Time { return time.Unix(1797710400, 0).UTC() },
	}
	// Seed cursor
	seedRes, err := poller.PollOnce(ctx, target)
	if err != nil || seedRes.SkippedUnbound || !seedRes.Seeded {
		t.Fatalf("seed PollOnce = (%+v, %v), want seeded & bound", seedRes, err)
	}
	// Advance clock past interval and poll new_email -> Service.Accept
	poller.Now = func() time.Time { return time.Unix(1797710460, 0).UTC() }
	pollRes, err := poller.PollOnce(ctx, target)
	if err != nil || pollRes.SkippedUnbound || pollRes.Accepted != 1 {
		t.Fatalf("event PollOnce = (%+v, %v), want Accepted=1 & bound", pollRes, err)
	}
	if adapterCalls != 2 {
		t.Fatalf("adapterCalls = %d, want 2", adapterCalls)
	}

	// Deliver via real Sender.Send to in-process receiver checking exact Django HKDF+HMAC contract.
	var persistedBody []byte
	var persistedPath string
	receiverSender := &Sender{
		client: &http.Client{
			Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
				raw, err := io.ReadAll(r.Body)
				if err != nil {
					return nil, err
				}
				persistedPath = r.URL.Path
				if r.URL.Path != "/agentcc/internal/connector-triggers/deliveries/org-vec/agent-vec" {
					t.Errorf("unexpected delivery path: %s", r.URL.Path)
				}
				// Recompute key purely from goldenSecret + (org, agent, "trig-" + subscription header)
				master, err := hkdf.Key(sha256.New, []byte(goldenSecret), []byte(deliveryKeyHKDFSalt), deliveryKeyHKDFInfo, 32)
				if err != nil {
					return nil, err
				}
				subHdr := r.Header.Get("X-Omega-Trigger-Subscription")
				recvKey, err := hkdf.Key(sha256.New, master, []byte(deliveryKeyHKDFSalt), string(lengthPrefixed("org-vec", "agent-vec", "trig-"+subHdr)), 32)
				if err != nil {
					return nil, err
				}
				digest := sha256.Sum256(raw)
				fields := []string{
					r.Header.Get("X-Omega-Trigger-Version"),
					r.Header.Get("X-Omega-Trigger-Timestamp"),
					subHdr,
					r.Header.Get("X-Omega-Trigger-Delivery"),
					hex.EncodeToString(digest[:]),
				}
				var frame []byte
				for _, f := range fields {
					frame = binary.BigEndian.AppendUint32(frame, uint32(len(f)))
					frame = append(frame, f...)
				}
				mac := hmac.New(sha256.New, recvKey)
				_, _ = mac.Write(frame)
				wantSig := hex.EncodeToString(mac.Sum(nil))
				if r.Header.Get("X-Omega-Trigger-Signature") != wantSig || r.Header.Get("X-Omega-Signature") != wantSig {
					return &http.Response{
						StatusCode: http.StatusUnauthorized,
						Body:       io.NopCloser(strings.NewReader(`{"error":"invalid_signature"}`)),
						Header:     make(http.Header),
					}, nil
				}
				persistedBody = append([]byte(nil), raw...)
				respBody, _ := json.Marshal(map[string]any{"status": "accepted", "runId": "trig-per-user-run-1"})
				return &http.Response{
					StatusCode: http.StatusAccepted,
					Body:       io.NopCloser(bytes.NewReader(respBody)),
					Header:     http.Header{"Content-Type": []string{"application/json"}},
				}, nil
			}),
		},
	}

	worker := &Worker{Service: svc, Keys: cp, Sender: receiverSender}
	progressed, err := worker.Step(ctx, "org-vec")
	if err != nil || !progressed {
		t.Fatalf("worker.Step = (%v, %v), want (true, nil)", progressed, err)
	}
	if persistedPath != "/agentcc/internal/connector-triggers/deliveries/org-vec/agent-vec" {
		t.Fatalf("delivery receiver did not receive request at expected path: %q", persistedPath)
	}
	if !bytes.Equal(persistedBody, []byte(goldenBody)) {
		t.Fatalf("persisted body = %s, want %s", persistedBody, goldenBody)
	}
	snap, err := svc.Snapshot(ctx, "org-vec")
	if err != nil {
		t.Fatal(err)
	}
	receipts := snap.Receipts[sub.ID]
	if len(receipts) != 1 || receipts[0].Status != "delivered" || receipts[0].RunID != "trig-per-user-run-1" {
		t.Fatalf("unexpected delivery receipts: %+v", receipts)
	}
}

type pollAdapterFunc func(context.Context, PollTarget, string) (PollBatch, error)

func (f pollAdapterFunc) Poll(ctx context.Context, target PollTarget, cursor string) (PollBatch, error) {
	return f(ctx, target, cursor)
}

// Until the settings of the organizations are loaded, one that is missing is
// unknown: its events wait, and nobody is told that a trigger does not exist.
func TestControlPlaneWaitsForTheSettings(t *testing.T) {
	cp, tenants, _, _, adminToken, _ := controlPlaneFixture(t)
	ctx := context.Background()
	scope := Scope{Org: "org-b", Agent: "agent-1"}
	b, err := cp.Resolve(ctx, scope, "gh-shared", "push", "sub-1")
	if err != nil {
		t.Fatal(err)
	}
	loaded, complete := false, false
	cp.tenantsLoaded = func() (bool, bool) { return loaded, complete }
	check := func(want int) {
		t.Helper()
		_, resolve := cp.Resolve(ctx, scope, "gh-shared", "push", "sub-1")
		_, _, _, endpoint := cp.ResolveEndpoint(ctx, b.Endpoint.ID)
		_, key := cp.SigningKey(ctx, b)
		r := httptest.NewRequest("GET", "/", nil)
		r.Header.Set("Authorization", "Bearer "+adminToken)
		_, admin := cp.AdminScope(ctx, r, scope.Org, scope.Agent, "")
		for name, err := range map[string]error{"resolve": resolve, "endpoint": endpoint, "key": key, "admin": admin} {
			var e *Error
			if want == 200 && err != nil || want != 200 && (!errors.As(err, &e) || e.Status != want) {
				t.Errorf("%s: %v, want %d", name, err, want)
			}
		}
	}
	cfg := tenants.Get("org-b")
	if err := tenants.Delete("org-b"); err != nil {
		t.Fatal(err)
	}
	check(503)
	if orgs, err := cp.Organizations(ctx); err == nil {
		t.Fatalf("work begins before the settings are loaded: %v", orgs)
	}
	// Loaded, but the settings of some organization could not be built.
	loaded = true
	check(503)
	if orgs, err := cp.Organizations(ctx); err != nil || !slices.Contains(orgs, "org-b") {
		t.Fatalf("orgs=%v %v", orgs, err)
	}
	complete = true
	check(404)
	if err := tenants.Set("org-b", cfg); err != nil {
		t.Fatal(err)
	}
	check(200)
	tenants.SuspendUnbuilt([]string{"org-b"}, nil, tenants.Generation())
	check(503)
}

func TestControlPlaneListsTheConnectedAppsOfAnOrg(t *testing.T) {
	cp, tenants, idx, _, _, trigAdminToken := controlPlaneFixture(t)
	admin := httptest.NewRequest(http.MethodGet, "/", nil)
	if _, err := cp.ConnectedApps(context.Background(), admin, "org-a"); !errors.Is(err, notFound) {
		t.Fatalf("without the admin credential: %v", err)
	}
	admin.Header.Set("Authorization", "Bearer "+trigAdminToken)
	list := func(org string) string {
		t.Helper()
		apps, err := cp.ConnectedApps(context.Background(), admin, org)
		if err != nil {
			t.Fatalf("%s: %v", org, err)
		}
		raw, err := json.Marshal(apps)
		if err != nil {
			t.Fatal(err)
		}
		return string(raw)
	}
	const (
		push = `{"connectorId":"gh-shared","title":"GitHub","events":[{"event":"push","description":"Push to repository branch.","delivery":"webhook"}]}`
		mail = `{"connectorId":"gmail-shared","title":"Gmail","events":[{"event":"new_email","description":"New email message arrived.","delivery":"poll"}]}`
	)
	// The personal connection of org-a is not there, and org-b sees only its own.
	if got := list("org-a"); got != "["+push+","+mail+"]" {
		t.Fatalf("org-a: %s", got)
	}
	if got := list("org-b"); got != "["+push+"]" {
		t.Fatalf("org-b: %s", got)
	}
	if len(idx.orgs) != 0 || len(idx.endpoints) != 0 {
		t.Fatalf("a list wrote to the index: %v %v", idx.orgs, idx.endpoints)
	}

	set := func(change func(*tenant.MCPOrgConfig)) {
		t.Helper()
		cfg := *tenants.Get("org-a")
		mcp := *cfg.MCP
		mcp.Servers = maps.Clone(mcp.Servers)
		change(&mcp)
		cfg.MCP = &mcp
		if err := tenants.Set("org-a", &cfg); err != nil {
			t.Fatal(err)
		}
	}
	set(func(m *tenant.MCPOrgConfig) {
		off := false
		hub, gmail := *m.Servers["gh-shared"], *m.Servers["gmail-shared"]
		hub.Enabled = &off
		signedOut := *gmail.Credential
		signedOut.State = "reconnect_required"
		gmail.Credential = &signedOut
		m.Servers["gh-shared"], m.Servers["gmail-shared"] = &hub, &gmail
		m.Servers["own"] = &tenant.MCPServerOrgConfig{URL: "https://tools.example.com/mcp"}
	})
	if got := list("org-a"); got != "[]" {
		t.Fatalf("switched off, signed out and without events: %s", got)
	}
	// An org without any app has an empty list: no settings of apps, the empty ones
	// from before its first connection, all switched off, or not known here at all.
	set(func(m *tenant.MCPOrgConfig) { m.Enabled = false })
	for org, settings := range map[string]string{"org-none": `{}`, "org-empty": `{"mcp":{}}`} {
		var cfg tenant.OrgConfig
		if err := json.Unmarshal([]byte(settings), &cfg); err != nil {
			t.Fatal(err)
		}
		if err := tenants.Set(org, &cfg); err != nil {
			t.Fatal(err)
		}
	}
	for _, org := range []string{"org-a", "org-none", "org-empty", "org-c"} {
		if got := list(org); got != "[]" {
			t.Fatalf("%s without any app: %s", org, got)
		}
	}
	for _, org := range []string{"", "org/a"} {
		if apps, err := cp.ConnectedApps(context.Background(), admin, org); !errors.Is(err, notFound) || apps != nil {
			t.Fatalf("%q: %v %v", org, apps, err)
		}
	}
	cp.tenantsLoaded = func() (bool, bool) { return true, false }
	if _, err := cp.ConnectedApps(context.Background(), admin, "org-c"); !errors.Is(err, unavailable) {
		t.Fatalf("an org that may only be unread is said to have no apps: %v", err)
	}
}

// A connection that is switched off is another answer than one that is not there,
// for the events that are kept; for everybody else both are a 404.
func TestControlPlaneTellsAConnectionThatIsOff(t *testing.T) {
	cp, tenants, _, _, _, _ := controlPlaneFixture(t)
	resolve := func(connector string) (off bool) {
		t.Helper()
		_, err := cp.Resolve(context.Background(), Scope{Org: "org-a", Agent: "agent-a"}, connector, "push", "sub-1")
		var e *Error
		if !errors.As(err, &e) || e.Status != 404 || e.Code != "trigger_not_found" {
			t.Fatalf("%s: %v", connector, err)
		}
		return errors.Is(err, switchedOff)
	}
	if resolve("nonexistent") {
		t.Fatal("a connection that is not there is said to be switched off")
	}
	cfg := *tenants.Get("org-a")
	mcp := *cfg.MCP
	mcp.Servers = maps.Clone(mcp.Servers)
	server := *mcp.Servers["gh-shared"]
	off := false
	server.Enabled = &off
	mcp.Servers["gh-shared"], cfg.MCP = &server, &mcp
	if err := tenants.Set("org-a", &cfg); err != nil {
		t.Fatal(err)
	}
	if !resolve("gh-shared") {
		t.Fatal("a connection that is switched off is said to be gone")
	}
	mcp.Enabled = false
	if err := tenants.Set("org-a", &cfg); err != nil {
		t.Fatal(err)
	}
	if !resolve("gh-shared") {
		t.Fatal("with all connections switched off, one is said to be gone")
	}
}
