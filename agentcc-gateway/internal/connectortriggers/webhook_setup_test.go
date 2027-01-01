package connectortriggers

import (
	"bytes"
	"context"
	"errors"
	"io/fs"
	"maps"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"testing/fstest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type memoryWebhookSecrets struct {
	mu   sync.Mutex
	rows map[string]map[string][]byte
	fail bool
}

func (m *memoryWebhookSecrets) GetWebhookSecret(_ context.Context, org, id string) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return nil, errors.New("down")
	}
	return bytes.Clone(m.rows[org][id]), nil
}

func (m *memoryWebhookSecrets) SwapWebhookSecret(_ context.Context, org, id string, old, next []byte) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return false, errors.New("down")
	}
	if !bytes.Equal(m.rows[org][id], old) {
		return false, nil
	}
	if m.rows[org] == nil {
		m.rows[org] = map[string][]byte{}
	}
	m.rows[org][id] = bytes.Clone(next)
	return true, nil
}

func (m *memoryWebhookSecrets) ListWebhookSecrets(_ context.Context, org string) (map[string][]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return nil, errors.New("down")
	}
	return maps.Clone(m.rows[org]), nil
}

type webhookSetupRig struct {
	t       *testing.T
	cp      *ControlPlane
	tenants *tenant.Store
	secrets *memoryWebhookSecrets
	now     time.Time
}

const webhookSetupBase = "https://gateway.example.com"

// The shipped records of the apps these tests connect. All of them take minutes
// to read under the race detector.
var shippedCatalog = sync.OnceValues(func() (*manifest.Catalog, error) {
	shipped, some := os.DirFS("../../catalog/connectors"), fstest.MapFS{}
	dirs := []string{"platforms"}
	for _, app := range []string{"github", "stripe", "mollie", "slack", "twilio", "shopify", "gmail"} {
		dirs = append(dirs, "apps/"+app)
	}
	for _, dir := range dirs {
		if err := fs.WalkDir(shipped, dir, func(name string, entry fs.DirEntry, err error) error {
			if err != nil || entry.IsDir() {
				return err
			}
			data, err := fs.ReadFile(shipped, name)
			some[name] = &fstest.MapFile{Data: data}
			return err
		}); err != nil {
			return nil, err
		}
	}
	return manifest.LoadDir(some)
})

// newWebhookSetupRig uses the shipped records of the apps, with one connection each.
func newWebhookSetupRig(t *testing.T) *webhookSetupRig {
	t.Helper()
	catalog, err := shippedCatalog()
	if err != nil {
		t.Fatal(err)
	}
	r := &webhookSetupRig{t: t, tenants: tenant.NewStore(), secrets: &memoryWebhookSecrets{rows: map[string]map[string][]byte{}}, now: time.Date(2026, 12, 31, 12, 0, 0, 0, time.UTC)}
	r.connect("org-a", "active", 1)
	r.connect("org-b", "active", 1)
	r.cp, err = NewControlPlane(ControlPlaneOptions{
		Tenants: r.tenants, Catalog: catalog, Index: newMemoryControlPlaneIndex(),
		StateKeys: []string{strings.Repeat("k", 32)}, DeliveryBaseURL: "https://control-plane.example.com",
		Secrets: r.secrets, SecretCodec: expiringCodec{now: func() time.Time { return r.now }}, PublicBaseURL: webhookSetupBase,
		Now: func() time.Time { return r.now },
	})
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func (r *webhookSetupRig) connect(org, state string, revision int64) {
	r.t.Helper()
	servers := map[string]*tenant.MCPServerOrgConfig{}
	for id, ref := range map[string]string{
		"github": "github/remote-pat", "stripe": "stripe/agent-key", "mollie": "mollie/mcp", "slack": "slack/mcp",
		"twilio": "twilio/futureagi-rest", "shopify": "shopify/futureagi-rest", "gmail": "gmail/futureagi-rest",
	} {
		servers[id] = &tenant.MCPServerOrgConfig{URL: "https://" + id + ".example.com/mcp", CatalogRef: ref, Credential: &tenant.MCPServerCredential{Mode: "shared", CredentialID: "cred-" + org + "-" + id, State: state, Revision: revision}}
	}
	servers["github-own"] = &tenant.MCPServerOrgConfig{URL: "https://github.example.com/mcp", CatalogRef: "github/remote-pat", Credential: &tenant.MCPServerCredential{Mode: "per_user", State: "active"}}
	if err := r.tenants.Set(org, &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{Enabled: true, Servers: servers}}); err != nil {
		r.t.Fatal(err)
	}
}

func (r *webhookSetupRig) setup(org, connector, actor string) WebhookSetup {
	r.t.Helper()
	got, err := r.cp.WebhookSetup(context.Background(), Scope{Org: org, Actor: actor}, connector)
	if err != nil {
		r.t.Fatalf("setup of %s/%s: %v", org, connector, err)
	}
	return got
}

// deliver sends what the vendor would, signed with secret, to the address of
// event, and returns the code of the refusal ("" when it is accepted).
func (r *webhookSetupRig) deliver(url, secret, event string) string {
	r.t.Helper()
	id, ok := strings.CutPrefix(url, webhookSetupBase+WebhookIngressPath)
	if !ok {
		r.t.Fatalf("address %q", url)
	}
	ep, vendor, key, err := r.cp.ResolveEndpoint(context.Background(), id)
	var refused *Error
	if errors.As(err, &refused) {
		return refused.Code
	}
	if vendor.Format == "twilio-sha1" {
		vendor.PublicURL = webhookSetupBase
	}
	got, err := ReadVerifiedEvent(httptest.NewRecorder(), signedDelivery(r.t, vendor, []byte(secret), "evt-1", event, r.now), vendor, key, ep.ConnectorID, func() time.Time { return r.now })
	if errors.As(err, &refused) {
		return refused.Code
	}
	if err != nil || got.ID != "evt-1" {
		r.t.Fatalf("event %+v, %v", got, err)
	}
	return ""
}

func TestGeneratedWebhookSecretVerifiesVendorDeliveries(t *testing.T) {
	r, ctx := newWebhookSetupRig(t), context.Background()
	for _, connector := range []string{"github", "mollie", "stripe", "slack", "twilio", "shopify"} {
		for _, event := range r.setup("org-a", connector, "").Events {
			if event.SecretMode != SecretModeGenerated || event.HasVendorSecret || event.VendorSecretSetAt != nil {
				t.Fatalf("%s: %+v", connector, event)
			}
			got, _, err := r.cp.RevealWebhookSecret(ctx, Scope{Org: "org-a"}, connector, event.Event)
			if err != nil || len(got.Secret) != 64 || got.Event != event.Event {
				t.Fatalf("%s reveal = %+v, %v", connector, got, err)
			}
			if code := r.deliver(event.WebhookURL, got.Secret, event.Event); code != "" {
				t.Errorf("%s %s refused: %s", connector, event.Event, code)
			}
			if code := r.deliver(event.WebhookURL, got.Secret+"x", event.Event); code != "signature_invalid" {
				t.Errorf("%s %s with another secret: %q", connector, event.Event, code)
			}
		}
	}
	// What each vendor expects of the person who sets it up.
	for connector, issued := range map[string]bool{"github": false, "mollie": false, "stripe": true, "slack": true, "twilio": true, "shopify": true} {
		if got := r.setup("org-a", connector, "").Events[0]; got.VendorIssued != issued || got.SignsURL != (connector == "twilio") {
			t.Errorf("%s: vendorIssued=%v signsUrl=%v", connector, got.VendorIssued, got.SignsURL)
		}
	}
	// Gmail is polled: it has nothing to register.
	if got := r.setup("org-a", "gmail", ""); len(got.Events) != 0 {
		t.Errorf("gmail: %+v", got.Events)
	}
}

func TestVendorWebhookSecretReplacesTheGeneratedOne(t *testing.T) {
	const event, whsec = "checkout.session.completed", "whsec_test_12345"
	r, ctx, scope := newWebhookSetupRig(t), context.Background(), Scope{Org: "org-a"}
	url := r.setup("org-a", "stripe", "").Events[0].WebhookURL
	generated, _, err := r.cp.RevealWebhookSecret(ctx, scope, "stripe", event)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := r.cp.SetVendorWebhookSecret(ctx, scope, "stripe", event, whsec); err != nil {
		t.Fatal(err)
	}
	if code := r.deliver(url, whsec, event); code != "" {
		t.Fatalf("vendor secret refused: %s", code)
	}
	if code := r.deliver(url, generated.Secret, event); code != "signature_invalid" {
		t.Fatalf("generated secret beside the vendor's: %q", code)
	}
	row := r.setup("org-a", "stripe", "").Events[0]
	if row.SecretMode != SecretModeVendor || !row.HasVendorSecret || row.VendorSecretSetAt == nil {
		t.Fatalf("status = %+v", row)
	}
	// Neither of the calls that answer with a secret says anything of the vendor's.
	for name, call := range map[string]func(context.Context, Scope, string, string) (WebhookSecret, Endpoint, error){"reveal": r.cp.RevealWebhookSecret, "rotate": r.cp.RotateWebhookSecret} {
		if got, _, err := call(ctx, scope, "stripe", event); !errors.Is(err, errVendorSecretInUse) || got.Secret != "" {
			t.Errorf("%s = %+v, %v", name, got, err)
		}
	}
	// It counts for one event of one connection of one org.
	if other := r.setup("org-a", "stripe", "").Events[1]; other.HasVendorSecret || r.setup("org-b", "stripe", "").Events[0].HasVendorSecret {
		t.Error("the secret reached another endpoint")
	}
	otherURL := r.setup("org-b", "stripe", "").Events[0].WebhookURL
	if _, _, err := r.cp.RevealWebhookSecret(ctx, Scope{Org: "org-b"}, "stripe", event); err != nil || otherURL == url {
		t.Fatal(err, otherURL)
	}
	if code := r.deliver(otherURL, whsec, event); code != "signature_invalid" {
		t.Errorf("org-b took org-a's secret: %q", code)
	}
	// A record copied to another org does not open, and nothing replaces it.
	id, otherID := strings.TrimPrefix(url, webhookSetupBase+WebhookIngressPath), strings.TrimPrefix(otherURL, webhookSetupBase+WebhookIngressPath)
	own := r.secrets.rows["org-b"][otherID]
	r.secrets.rows["org-b"][otherID] = r.secrets.rows["org-a"][id]
	if code := r.deliver(otherURL, whsec, event); code != "trigger_unavailable" {
		t.Errorf("copied record: %q", code)
	}
	r.secrets.rows["org-b"][otherID] = own
	r.secrets.fail = true
	if code := r.deliver(url, generated.Secret, event); code != "trigger_unavailable" {
		t.Errorf("without the store: %q", code)
	}
	r.secrets.fail = false

	if _, err := r.cp.ClearVendorWebhookSecret(ctx, scope, "stripe", event); err != nil {
		t.Fatal(err)
	}
	fresh, _, err := r.cp.RevealWebhookSecret(ctx, scope, "stripe", event)
	if err != nil {
		t.Fatal(err)
	}
	for secret, want := range map[string]string{whsec: "signature_invalid", generated.Secret: "signature_invalid", fresh.Secret: ""} {
		if code := r.deliver(url, secret, event); code != want {
			t.Errorf("after clear: %q, want %q", code, want)
		}
	}
}

func TestRotatedWebhookSecretIsRefused(t *testing.T) {
	r, ctx, scope := newWebhookSetupRig(t), context.Background(), Scope{Org: "org-a"}
	url := r.setup("org-a", "github", "").Events[0].WebhookURL
	old, _, err := r.cp.RevealWebhookSecret(ctx, scope, "github", "push")
	if err != nil {
		t.Fatal(err)
	}
	fresh, _, err := r.cp.RotateWebhookSecret(ctx, scope, "github", "push")
	if err != nil || fresh.Secret == old.Secret {
		t.Fatal(err, "not rotated")
	}
	if again, _, err := r.cp.RevealWebhookSecret(ctx, scope, "github", "push"); err != nil || again != fresh {
		t.Fatal("reveal does not show the rotated secret", err)
	}
	if code := r.deliver(url, fresh.Secret, "push"); code != "" {
		t.Error("rotated secret refused:", code)
	}
	if code := r.deliver(url, old.Secret, "push"); code != "signature_invalid" {
		t.Errorf("old secret: %q", code)
	}
}

func TestDisconnectingEndsWebhookSecrets(t *testing.T) {
	const whsec = "vendor-issued-secret"
	r, ctx := newWebhookSetupRig(t), context.Background()

	// The org's connection: refused at once, and its secret goes with the purge.
	scope := Scope{Org: "org-a"}
	url := r.setup("org-a", "github", "").Events[0].WebhookURL
	ep, err := r.cp.SetVendorWebhookSecret(ctx, scope, "github", "push", whsec)
	if err != nil {
		t.Fatal(err)
	}
	if err := r.cp.ForgetWebhookSecrets(ctx, "org-a", "github", ""); err != nil {
		t.Fatal(err)
	}
	if code := r.deliver(url, whsec, "push"); code != "" {
		t.Fatalf("a purge of a live connection ended its webhook: %s", code)
	}
	r.connect("org-a", "revoked", 1)
	if code := r.deliver(url, whsec, "push"); code != "trigger_not_found" {
		t.Errorf("after disconnect: %q", code)
	}
	if _, err := r.cp.WebhookSetup(ctx, scope, "github"); !errors.Is(err, errNotConnected) {
		t.Errorf("setup after disconnect: %v", err)
	}
	if err := r.cp.ForgetWebhookSecrets(ctx, "org-a", "github", ""); err != nil {
		t.Fatal(err)
	}
	if raw := string(r.secrets.rows["org-a"][ep.ID]); strings.Contains(raw, "sealed") || !strings.Contains(raw, `"closed":true`) {
		t.Errorf("kept %s", raw)
	}
	r.connect("org-a", "active", 1)
	if code := r.deliver(url, whsec, "push"); code != "trigger_not_found" {
		t.Errorf("the old secret came back with the connection: %q", code)
	}
	// A new grant has a new address.
	r.connect("org-a", "active", 2)
	if r.setup("org-a", "github", "").Events[0].WebhookURL == url {
		t.Error("the address outlived the grant")
	}

	// A person's own: the gateway learns only from the purge that it ended.
	alice := Scope{Org: "org-a", Actor: "alice"}
	own := r.setup("org-a", "github-own", "alice").Events[0].WebhookURL
	shown, _, err := r.cp.RevealWebhookSecret(ctx, alice, "github-own", "push")
	if err != nil {
		t.Fatal(err)
	}
	if err := r.cp.ForgetWebhookSecrets(ctx, "org-a", "github-own", "bob"); err != nil {
		t.Fatal(err)
	}
	if code := r.deliver(own, shown.Secret, "push"); code != "" {
		t.Fatalf("bob's disconnect ended alice's webhook: %s", code)
	}
	if err := r.cp.ForgetWebhookSecrets(ctx, "org-a", "github-own", "alice"); err != nil {
		t.Fatal(err)
	}
	if code := r.deliver(own, shown.Secret, "push"); code != "trigger_not_found" {
		t.Errorf("after alice's disconnect: %q", code)
	}
	again, _, err := r.cp.RevealWebhookSecret(ctx, alice, "github-own", "push")
	if err != nil || again.Secret == shown.Secret {
		t.Fatal("the secret of the ended account is shown again", err)
	}
	if code := r.deliver(own, shown.Secret, "push"); code != "signature_invalid" {
		t.Errorf("the ended secret after a new setup: %q", code)
	}
	r.secrets.fail = true
	if err := r.cp.ForgetWebhookSecrets(ctx, "org-a", "github-own", "alice"); err == nil {
		t.Error("a purge that did not reach the store is confirmed")
	}
}

func TestWebhookSetupRefusals(t *testing.T) {
	r, ctx, scope := newWebhookSetupRig(t), context.Background(), Scope{Org: "org-a"}
	if _, err := r.cp.WebhookSetup(ctx, scope, "github-own"); !errors.Is(err, notFound) {
		t.Errorf("a personal connection without a person: %v", err)
	}
	if a, b := r.setup("org-a", "github-own", "alice"), r.setup("org-a", "github-own", "bob"); !a.Personal || a.Events[0].WebhookURL == b.Events[0].WebhookURL {
		t.Error("two people share an address")
	}
	if _, err := r.cp.WebhookSetup(ctx, scope, "missing"); !errors.Is(err, notFound) {
		t.Errorf("missing: %v", err)
	}
	var refused *Error
	if _, _, err := r.cp.RevealWebhookSecret(ctx, scope, "github", "nope"); !errors.As(err, &refused) || refused.Code != "event_unknown" {
		t.Errorf("unknown event: %v", err)
	}
	for _, secret := range []string{"", "short", " leading-space", "trailing-space ", "new\nline-secret", "non-ascii-é-secret", strings.Repeat("x", 513)} {
		if _, err := r.cp.SetVendorWebhookSecret(ctx, scope, "stripe", "checkout.session.completed", secret); !errors.Is(err, errVendorSecretFormat) {
			t.Errorf("secret %q: %v", secret, err)
		}
	}
	if len(r.secrets.rows["org-a"]) != 0 {
		t.Error("a refused change was stored")
	}
}

// Slack saves an address only when it gives back the value of a signed question.
func TestSlackAddressChallenge(t *testing.T) {
	now := time.Now()
	vendor := Vendor{Scheme: "hmac-sha256", Header: "X-Slack-Signature", Prefix: "v0=", Format: "slack-v0", Event: "app_mention", EventIDPointer: "/challenge", EventTypePointer: "/type"}
	key := []byte("slack-signing-secret")
	read := func(signer []byte, contentTypes ...string) (VerifiedEvent, error) {
		r := signedDelivery(t, vendor, signer, "3eZbrw1aB", "url_verification", now)
		r.Header["Content-Type"] = contentTypes
		return ReadVerifiedEvent(httptest.NewRecorder(), r, vendor, key, "slack", func() time.Time { return now })
	}
	for _, contentType := range []string{"application/json", "application/json; charset=utf-8", "Application/JSON"} {
		if got, err := read(key, contentType); err != nil || got.Challenge != "3eZbrw1aB" || got.ID != "" {
			t.Errorf("%q: challenge = %+v, %v", contentType, got, err)
		}
	}
	for name, contentTypes := range map[string][]string{
		"text": {"text/plain"}, "html": {"text/html"}, "missing": nil, "empty": {""}, "malformed": {"application/json; charset"},
		"like JSON": {"application/jsonp"}, "two": {"application/json", "text/html"},
	} {
		var refused *Error
		if got, err := read(key, contentTypes...); !errors.As(err, &refused) || refused.Status != 415 || got.Challenge != "" {
			t.Errorf("%s: challenge = %+v, %v", name, got, err)
		}
	}
	// The signature comes first: without it, nothing is said of the rest.
	for _, contentType := range []string{"application/json", "text/plain"} {
		var refused *Error
		if got, err := read([]byte("somebody-else"), contentType); !errors.As(err, &refused) || refused.Status != 401 || got.Challenge != "" {
			t.Errorf("%q, unsigned: challenge = %+v, %v", contentType, got, err)
		}
	}
}

func TestOpenEndpointAcceptsBeforeATriggerExists(t *testing.T) {
	r, ctx, scope := newWebhookSetupRig(t), context.Background(), Scope{Org: "org-a"}
	service := &Service{Store: &subscriptionMemory{rows: map[string][]byte{}}, Resolver: r.cp, Codec: expiringCodec{now: func() time.Time { return r.now }}, Now: func() time.Time { return r.now }}
	open := func() (Endpoint, WebhookSetup) {
		_, ep, err := r.cp.RevealWebhookSecret(ctx, scope, "github", "push")
		if err != nil {
			t.Fatal(err)
		}
		for range 2 {
			if err := service.OpenEndpoint(ctx, ep); err != nil {
				t.Fatal(err)
			}
		}
		setup := r.setup("org-a", "github", "")
		if err := service.AddWebhookHealth(ctx, "org-a", &setup); err != nil {
			t.Fatal(err)
		}
		return ep, setup
	}
	ep, setup := open()
	if h := setup.Events[0].Health; h != (WebhookHealth{}) {
		t.Errorf("health before any event = %+v", h)
	}
	event := VerifiedEvent{ID: "evt-1", Digest: strings.Repeat("a", 64), Envelope: []byte(`{"event":"push","connectorId":"github","data":{}}`), DigestReplay: true, StickyReplay: true}
	if ids, _, err := service.Accept(ctx, ep, event); err != nil || len(ids) != 0 {
		t.Fatal(ids, err)
	}
	if _, setup = open(); setup.Events[0].Health.LastReceivedAt == nil || !setup.Events[0].Health.LastReceivedAt.Equal(r.now) || setup.Events[1].Health.LastReceivedAt != nil {
		t.Errorf("health = %+v", setup.Events)
	}
	// A trigger counts, and the address of a replaced connection that none uses goes.
	if _, err := service.Create(ctx, Scope{Org: "org-a", Agent: "agent"}, []byte(`{"connectorId":"github","event":"push"}`)); err != nil {
		t.Fatal(err)
	}
	if _, setup = open(); setup.Events[0].Health.Triggers != 1 {
		t.Errorf("health = %+v", setup.Events[0].Health)
	}
	r.connect("org-a", "active", 2)
	second, _ := open()
	r.connect("org-a", "active", 3)
	third, _ := open()
	state, err := service.Snapshot(ctx, "org-a")
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := state.Endpoints[second.ID]; ok || state.Endpoints[ep.ID] != ep || state.Endpoints[third.ID] != third {
		t.Errorf("endpoints = %v", state.Endpoints)
	}
}
