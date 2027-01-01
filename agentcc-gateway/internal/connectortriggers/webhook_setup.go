package connectortriggers

import (
	"context"
	"crypto/hkdf"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	// WebhookIngressPath precedes the endpoint ID in the address a vendor calls.
	WebhookIngressPath = "/v1/connectors/triggers/"

	SecretModeGenerated = "generated"
	SecretModeVendor    = "vendor"

	webhookSecretPurpose = "connector_trigger_secret" // mcp.StatePurposeConnectorTriggerSecret
	// A vendor's secret is good until it is replaced, cleared or its connection
	// ends, but the codec wants an end.
	webhookSecretTTL      = 100 * 365 * 24 * time.Hour
	minVendorSecretLength = 8
	maxVendorSecretLength = 512
)

var (
	errNotConnected       = &Error{409, "connector_not_connected"}
	errVendorSecretInUse  = &Error{409, "webhook_secret_vendor_issued"}
	errVendorSecretFormat = &Error{400, "webhook_secret_invalid"}
)

// WebhookSecretStore keeps, per org, one bounded record per webhook endpoint.
// A record never holds a secret in plaintext.
type WebhookSecretStore interface {
	GetWebhookSecret(ctx context.Context, org, endpointID string) ([]byte, error)
	SwapWebhookSecret(ctx context.Context, org, endpointID string, old, next []byte) (bool, error)
	ListWebhookSecrets(ctx context.Context, org string) (map[string][]byte, error)
}

// webhookSecretRecord says which secret an endpoint is verified with. Without
// a record it is the first generated one, which nobody has been shown.
type webhookSecretRecord struct {
	ConnectorID string `json:"connector_id"`
	Event       string `json:"event"`
	Owner       string `json:"owner,omitempty"`
	// Generation counts the generated secrets that are no longer accepted.
	Generation uint64 `json:"generation,omitempty"`
	// Sealed is the vendor's own secret. While it is there, only it is accepted.
	Sealed      string    `json:"sealed,omitempty"`
	VendorSetAt time.Time `json:"vendor_set_at,omitzero"`
	// Closed: the account was disconnected. Nothing is accepted until somebody
	// sets the webhook up again.
	Closed bool `json:"closed,omitempty"`
}

// sealedWebhookSecret ties the secret to its endpoint, so that a record copied
// to another org or endpoint does not open.
type sealedWebhookSecret struct {
	Org        string `json:"org"`
	EndpointID string `json:"endpoint_id"`
	Secret     string `json:"secret"`
}

// WebhookSetup is what a person needs to register the webhooks of a connection
// with its vendor. It never holds a secret.
type WebhookSetup struct {
	ConnectorID string              `json:"connectorId"`
	Title       string              `json:"title"`
	Personal    bool                `json:"personal"`
	Events      []WebhookEventSetup `json:"events"`
}

type WebhookEventSetup struct {
	Event       string `json:"event"`
	Description string `json:"description"`
	// WebhookURL is empty while server.connector_trigger_public_url is unset.
	WebhookURL  string `json:"webhookUrl"`
	WebhookPath string `json:"webhookPath"`
	// SignsURL: the vendor signs the address it calls, so the gateway itself
	// must know its public address.
	SignsURL          bool       `json:"signsUrl"`
	SecretMode        string     `json:"secretMode"`
	HasVendorSecret   bool       `json:"hasVendorSecret"`
	VendorSecretSetAt *time.Time `json:"vendorSecretSetAt,omitempty"`
	// VendorIssued: this vendor makes the secret and takes none of ours.
	VendorIssued bool          `json:"vendorIssued"`
	Health       WebhookHealth `json:"health"`

	Endpoint Endpoint `json:"-"`
}

// WebhookHealth tells whether events arrive, and what became of the last one.
type WebhookHealth struct {
	Triggers       int        `json:"triggers"`
	LastReceivedAt *time.Time `json:"lastReceivedAt,omitempty"`
	LastFiredAt    *time.Time `json:"lastFiredAt,omitempty"`
	LastStatus     string     `json:"lastStatus,omitempty"`
}

// WebhookSecret is the answer to an explicit request to see a generated secret.
type WebhookSecret struct {
	Event  string `json:"event"`
	Secret string `json:"secret"`
}

// vendorIssuedApps make the signing secret themselves, although the format of
// their signature does not say so.
var vendorIssuedApps = map[string]bool{"docusign": true, "linear": true, "sentry": true, "shopify": true}

func vendorIssuesSecret(appID, format string) bool {
	return format == "stripe-v1" || format == "slack-v0" || format == "twilio-sha1" || vendorIssuedApps[appID]
}

type webhookBinding struct {
	app       *manifest.App
	provider  *manifest.Provider
	conn      connectionState
	events    []manifest.TriggerEvent
	endpoints []Endpoint
}

// webhookBinding authorizes scope for connector as Resolve does, and names the
// endpoint of each of its webhook events.
func (c *ControlPlane) webhookBinding(scope Scope, connector string) (webhookBinding, error) {
	var none webhookBinding
	if c == nil || c.tenants == nil || c.index == nil || c.secrets == nil || c.secretCodec == nil {
		return none, unavailable
	}
	if !validSafeSegment(scope.Org) || !validID(connector) {
		return none, notFound
	}
	cfg, err := c.settings(scope.Org)
	if err != nil {
		return none, err
	}
	srv, ok := cfg.MCPServer(connector)
	if !ok {
		return none, notFound
	}
	if !srv.Enabled {
		return none, switchedOff
	}
	b, err := c.bindWebhooks(scope, connector, srv)
	if err != nil {
		return none, err
	}
	if !b.conn.active {
		return none, errNotConnected
	}
	return b, nil
}

func (c *ControlPlane) bindWebhooks(scope Scope, connector string, srv tenant.MCPServerSettings) (webhookBinding, error) {
	app, provider, ok := c.lookupManifest(srv.CatalogRef)
	if !ok {
		return webhookBinding{}, notFound
	}
	conn, err := evaluateConnection(connector, srv, scope.Actor)
	if err != nil {
		return webhookBinding{}, err
	}
	b := webhookBinding{app: app, provider: provider, conn: conn}
	epoch := computeKeyEpoch(app.ID, "webhook", srv, conn)
	for _, ev := range manifest.TriggerEvents(app, provider, c.adapterAuthorizer(app.ID)) {
		if ev.Delivery != "webhook" {
			continue
		}
		b.events = append(b.events, ev)
		b.endpoints = append(b.endpoints, Endpoint{
			Org: scope.Org, Account: conn.account, ConnectorID: connector, ProviderID: app.ID,
			ID:       c.deriveWebhookEndpointID(scope.Org, conn.account, connector, app.ID, provider.ID, epoch, ev.Event),
			KeyEpoch: epoch, Event: ev.Event,
		})
	}
	return b, nil
}

func (c *ControlPlane) webhookSecretRecord(ctx context.Context, ep Endpoint) (webhookSecretRecord, []byte, error) {
	var rec webhookSecretRecord
	if c.secrets == nil {
		return rec, nil, nil
	}
	raw, err := c.secrets.GetWebhookSecret(ctx, ep.Org, ep.ID)
	if err != nil {
		return rec, nil, unavailable
	}
	if len(raw) != 0 && decodeTrigger(raw, &rec) != nil {
		return rec, nil, unavailable
	}
	return rec, raw, nil
}

// webhookKey returns the one key deliveries to ep are verified with now. What
// cannot be read is unavailable, never replaced by another key.
func (c *ControlPlane) webhookKey(ctx context.Context, ep Endpoint) ([]byte, error) {
	rec, _, err := c.webhookSecretRecord(ctx, ep)
	if err != nil {
		return nil, err
	}
	if rec.Closed {
		return nil, notFound
	}
	if rec.Sealed == "" {
		return c.generatedWebhookSecret(ep, rec.Generation)
	}
	if c.secretCodec == nil {
		return nil, unavailable
	}
	raw, err := c.secretCodec.Open(webhookSecretPurpose, rec.Sealed)
	var sealed sealedWebhookSecret
	if err != nil || decodeTrigger(raw, &sealed) != nil || sealed.Org != ep.Org || sealed.EndpointID != ep.ID || sealed.Secret == "" {
		return nil, unavailable
	}
	return []byte(sealed.Secret), nil
}

// generatedWebhookSecret derives our secret for ep strictly from persistent
// control-plane state keys, never from upstream MCP credentials. It is text: a
// person pastes it at the vendor, which signs with the bytes of that text.
func (c *ControlPlane) generatedWebhookSecret(ep Endpoint, generation uint64) ([]byte, error) {
	if c == nil || len(c.vendorKeyMaster) < minControlPlaneKeyBytes {
		return nil, unavailable
	}
	if !validSafeSegment(ep.Org) || !validID(ep.Account) || !validID(ep.ConnectorID) || !validID(ep.ProviderID) || !validID(ep.ID) || !validID(ep.KeyEpoch) || !validID(ep.Event) {
		return nil, notFound
	}
	parts := []string{ep.Org, ep.Account, ep.ConnectorID, ep.ProviderID, ep.ID, ep.KeyEpoch, ep.Event}
	if generation > 0 {
		parts = append(parts, "generation", strconv.FormatUint(generation, 10))
	}
	key, err := hkdf.Key(sha256.New, c.vendorKeyMaster, []byte(vendorKeyHKDFSalt), string(lengthPrefixed(parts...)), 32)
	if err != nil {
		return nil, unavailable
	}
	return []byte(hex.EncodeToString(key)), nil
}

// WebhookSetup lists the webhook events of a connection with the address and
// the kind of secret of each. It changes nothing.
func (c *ControlPlane) WebhookSetup(ctx context.Context, scope Scope, connector string) (WebhookSetup, error) {
	b, err := c.webhookBinding(scope, connector)
	if err != nil {
		return WebhookSetup{}, err
	}
	out := WebhookSetup{ConnectorID: connector, Title: b.app.Name, Personal: b.conn.personal, Events: []WebhookEventSetup{}}
	for i, ev := range b.events {
		ep := b.endpoints[i]
		rec, _, err := c.webhookSecretRecord(ctx, ep)
		if err != nil {
			return WebhookSetup{}, err
		}
		row := WebhookEventSetup{
			Event: ev.Event, Description: ev.Description,
			WebhookPath: WebhookIngressPath + ep.ID,
			SignsURL:    ev.Signature.Format == "twilio-sha1",
			SecretMode:  SecretModeGenerated, VendorIssued: vendorIssuesSecret(b.app.ID, ev.Signature.Format),
			Endpoint: ep,
		}
		if c.publicBaseURL != "" {
			row.WebhookURL = c.publicBaseURL + row.WebhookPath
		}
		if rec.Sealed != "" {
			at := rec.VendorSetAt
			row.SecretMode, row.HasVendorSecret, row.VendorSecretSetAt = SecretModeVendor, true, &at
		}
		out.Events = append(out.Events, row)
	}
	return out, nil
}

// changeWebhookSecret applies change to the record of one event's endpoint and
// makes the endpoint reachable. The callback may repeat.
func (c *ControlPlane) changeWebhookSecret(ctx context.Context, scope Scope, connector, event string, change func(Endpoint, *webhookSecretRecord) error) (Endpoint, webhookSecretRecord, error) {
	var none webhookSecretRecord
	b, err := c.webhookBinding(scope, connector)
	if err != nil {
		return Endpoint{}, none, err
	}
	var ep Endpoint
	for _, candidate := range b.endpoints {
		if candidate.Event == event {
			ep = candidate
		}
	}
	if ep.ID == "" {
		return Endpoint{}, none, &Error{400, "event_unknown"}
	}
	for range 16 {
		rec, raw, err := c.webhookSecretRecord(ctx, ep)
		if err != nil {
			return Endpoint{}, none, err
		}
		rec.ConnectorID, rec.Event, rec.Owner, rec.Closed = connector, event, b.conn.owner, false
		if err := change(ep, &rec); err != nil {
			return Endpoint{}, none, err
		}
		next, err := json.Marshal(rec)
		if err != nil {
			return Endpoint{}, none, unavailable
		}
		if err := c.recordEndpoint(ctx, ep, b.provider.ID, b.conn); err != nil {
			return Endpoint{}, none, err
		}
		swapped, err := c.secrets.SwapWebhookSecret(ctx, scope.Org, ep.ID, raw, next)
		if err != nil {
			return Endpoint{}, none, unavailable
		}
		if swapped {
			return ep, rec, nil
		}
	}
	return Endpoint{}, none, unavailable
}

// recordEndpoint makes ep findable by its ID, for ResolveEndpoint.
func (c *ControlPlane) recordEndpoint(ctx context.Context, ep Endpoint, providerID string, conn connectionState) error {
	raw, err := json.Marshal(endpointRecord{
		Org: ep.Org, Account: ep.Account, ConnectorID: ep.ConnectorID, AppID: ep.ProviderID,
		ManifestProviderID: providerID, KeyEpoch: ep.KeyEpoch, Event: ep.Event,
		Personal: conn.personal, Owner: conn.owner,
	})
	if err != nil {
		return unavailable
	}
	if err := c.index.RecordOrg(ctx, ep.Org); err != nil {
		return unavailable
	}
	if err := c.index.PutEndpoint(ctx, ep.ID, raw); err != nil {
		return unavailable
	}
	return nil
}

// RevealWebhookSecret returns the generated secret of an event. A vendor's own
// secret is never returned.
func (c *ControlPlane) RevealWebhookSecret(ctx context.Context, scope Scope, connector, event string) (WebhookSecret, Endpoint, error) {
	return c.generated(ctx, scope, connector, event, func(*webhookSecretRecord) {})
}

// RotateWebhookSecret replaces the generated secret. The old one is refused
// from then on.
func (c *ControlPlane) RotateWebhookSecret(ctx context.Context, scope Scope, connector, event string) (WebhookSecret, Endpoint, error) {
	return c.generated(ctx, scope, connector, event, func(rec *webhookSecretRecord) { rec.Generation++ })
}

func (c *ControlPlane) generated(ctx context.Context, scope Scope, connector, event string, change func(*webhookSecretRecord)) (WebhookSecret, Endpoint, error) {
	ep, rec, err := c.changeWebhookSecret(ctx, scope, connector, event, func(_ Endpoint, rec *webhookSecretRecord) error {
		if rec.Sealed != "" {
			return errVendorSecretInUse
		}
		change(rec)
		return nil
	})
	if err != nil {
		return WebhookSecret{}, Endpoint{}, err
	}
	secret, err := c.generatedWebhookSecret(ep, rec.Generation)
	if err != nil {
		return WebhookSecret{}, Endpoint{}, err
	}
	return WebhookSecret{Event: event, Secret: string(secret)}, ep, nil
}

func validVendorSecret(secret string) bool {
	if len(secret) < minVendorSecretLength || len(secret) > maxVendorSecretLength || strings.TrimSpace(secret) != secret {
		return false
	}
	for i := 0; i < len(secret); i++ {
		if secret[i] < 0x20 || secret[i] > 0x7e {
			return false
		}
	}
	return true
}

// SetVendorWebhookSecret has deliveries of an event verified with the secret
// its vendor issued, and with nothing else.
func (c *ControlPlane) SetVendorWebhookSecret(ctx context.Context, scope Scope, connector, event, secret string) (Endpoint, error) {
	if !validVendorSecret(secret) {
		return Endpoint{}, errVendorSecretFormat
	}
	ep, _, err := c.changeWebhookSecret(ctx, scope, connector, event, func(ep Endpoint, rec *webhookSecretRecord) error {
		raw, err := json.Marshal(sealedWebhookSecret{Org: ep.Org, EndpointID: ep.ID, Secret: secret})
		if err != nil {
			return unavailable
		}
		sealed, err := c.secretCodec.Seal(webhookSecretPurpose, raw, webhookSecretTTL)
		if err != nil {
			return unavailable
		}
		rec.Sealed, rec.VendorSetAt = sealed, c.now()
		return nil
	})
	return ep, err
}

// ClearVendorWebhookSecret forgets the vendor's secret. A new generated one
// takes its place: one that was shown before stays refused.
func (c *ControlPlane) ClearVendorWebhookSecret(ctx context.Context, scope Scope, connector, event string) (Endpoint, error) {
	ep, _, err := c.changeWebhookSecret(ctx, scope, connector, event, func(_ Endpoint, rec *webhookSecretRecord) error {
		if rec.Sealed != "" {
			rec.forget()
		}
		return nil
	})
	return ep, err
}

func (rec *webhookSecretRecord) forget() {
	rec.Sealed, rec.VendorSetAt = "", time.Time{}
	rec.Generation++
}

// ForgetWebhookSecrets runs after a connection ended. With an owner it is that
// person's account, whose settings the gateway does not see, so all its webhook
// secrets end. Without one it is the org's, and those end that no longer belong
// to its live connection.
func (c *ControlPlane) ForgetWebhookSecrets(ctx context.Context, org, connector, owner string) error {
	if c == nil || c.secrets == nil {
		return nil
	}
	if !validSafeSegment(org) || !validID(connector) {
		return notFound
	}
	live := map[string]bool{}
	if owner == "" {
		cfg, err := c.settings(org)
		switch {
		case errors.Is(err, switchedOff):
			return nil
		case errors.Is(err, notFound):
			// The org uses no connected apps any more.
		case err != nil:
			return err
		default:
			if srv, ok := cfg.MCPServer(connector); ok && srv.CredentialState != "revoked" {
				b, err := c.bindWebhooks(Scope{Org: org}, connector, srv)
				if err == nil {
					for _, ep := range b.endpoints {
						live[ep.ID] = true
					}
				}
			}
		}
	}
	rows, err := c.secrets.ListWebhookSecrets(ctx, org)
	if err != nil {
		return unavailable
	}
	for id := range rows {
		if live[id] {
			continue
		}
		if err := c.closeWebhookSecret(ctx, org, id, connector, owner); err != nil {
			return err
		}
	}
	return nil
}

func (c *ControlPlane) closeWebhookSecret(ctx context.Context, org, id, connector, owner string) error {
	for range 16 {
		rec, raw, err := c.webhookSecretRecord(ctx, Endpoint{Org: org, ID: id})
		if err != nil {
			return err
		}
		if raw == nil || rec.Closed || rec.ConnectorID != connector || rec.Owner != owner {
			return nil
		}
		rec.forget()
		rec.Closed = true
		next, err := json.Marshal(rec)
		if err != nil {
			return unavailable
		}
		swapped, err := c.secrets.SwapWebhookSecret(ctx, org, id, raw, next)
		if err != nil {
			return unavailable
		}
		if swapped {
			return nil
		}
	}
	return unavailable
}

// OpenEndpoint accepts verified events at ep before an agent uses them, so that
// the test a vendor sends while its webhook is registered is not refused.
// Endpoints of earlier connections that no trigger uses are dropped.
func (s *Service) OpenEndpoint(ctx context.Context, ep Endpoint) error {
	personal := func(e Endpoint) bool { return strings.HasPrefix(e.Account, "user:") }
	return s.Update(ctx, ep.Org, func(state *State) error {
		used := map[string]bool{}
		for _, r := range state.Subscriptions {
			used[r.Binding.Endpoint.ID] = true
		}
		changed := false
		for id, old := range state.Endpoints {
			sameSlot := old.ConnectorID == ep.ConnectorID && old.Event == ep.Event && (old.Account == ep.Account || !personal(old) && !personal(ep))
			if id != ep.ID && sameSlot && !used[id] {
				delete(state.Endpoints, id)
				changed = true
			}
		}
		if old, ok := state.Endpoints[ep.ID]; ok {
			if old != ep {
				return &Error{409, "binding_changed"}
			}
			if !changed {
				return unchanged
			}
		}
		state.Endpoints[ep.ID] = ep
		return nil
	})
}

// AddWebhookHealth fills in what the org's state knows of the endpoints.
func (s *Service) AddWebhookHealth(ctx context.Context, org string, setup *WebhookSetup) error {
	state, err := s.Snapshot(ctx, org)
	if err != nil {
		return err
	}
	rows := map[string]*WebhookHealth{}
	for i := range setup.Events {
		rows[setup.Events[i].Endpoint.ID] = &setup.Events[i].Health
	}
	for _, r := range state.Subscriptions {
		row := rows[r.Binding.Endpoint.ID]
		if row == nil {
			continue
		}
		row.Triggers++
		if at := r.DTO.LastFiredAt; at != nil && (row.LastFiredAt == nil || at.After(*row.LastFiredAt)) {
			row.LastFiredAt, row.LastStatus = at, r.DTO.LastStatus
		}
	}
	for key, at := range state.ReplayAt {
		var parts []string
		if json.Unmarshal([]byte(key), &parts) != nil || len(parts) != 5 {
			continue
		}
		if row := rows[parts[2]]; row != nil && (row.LastReceivedAt == nil || at.After(*row.LastReceivedAt)) {
			row.LastReceivedAt = &at
		}
	}
	return nil
}
