package connectortriggers

import (
	"context"
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base32"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net"
	"net/http"
	"net/url"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	// TriggerActorTokenHeader carries a control-plane-signed actor assertion
	// for personal (per_user) connector trigger operations. Unsigned public
	// actor headers (such as X-User-Id or X-Actor) are never trusted.
	TriggerActorTokenHeader = "X-Agentcc-Trigger-Actor-Token"

	minControlPlaneKeyBytes = 32
	maxActorTokenBytes      = 2048
	maxActorTokenHorizon    = 24 * time.Hour

	endpointIDHKDFSalt  = "agentcc-connector-trigger-endpoint-id"
	endpointIDHKDFInfo  = "agentcc-connector-trigger-endpoint-id/v1"
	vendorKeyHKDFSalt   = "agentcc-connector-trigger-vendor-key"
	vendorKeyHKDFInfo   = "agentcc-connector-trigger-vendor-key/v1"
	deliveryKeyHKDFSalt = "agentcc-connector-trigger-delivery-key"
	deliveryKeyHKDFInfo = "agentcc-connector-trigger-delivery-key/v1"
	actorScopeHKDFSalt  = "agentcc-connector-trigger-actor-scope"
	actorScopeHKDFInfo  = "agentcc-connector-trigger-actor-scope/v1"
)

var (
	_ BindingResolver = (*ControlPlane)(nil)
	_ SigningKeys     = (*ControlPlane)(nil)
)

// TenantLookup reads live tenant configurations synced from the control plane.
type TenantLookup interface {
	Get(orgID string) *tenant.OrgConfig
	GetAll() map[string]*tenant.OrgConfig
}

// ControlPlaneIndex persists durable org membership and non-secret webhook
// endpoint reverse-lookup metadata across gateway replicas.
type ControlPlaneIndex interface {
	RecordOrg(ctx context.Context, org string) error
	ListOrgs(ctx context.Context) ([]string, error)
	PutEndpoint(ctx context.Context, endpointID string, raw []byte) error
	GetEndpoint(ctx context.Context, endpointID string) ([]byte, error)
}

// ControlPlaneOptions configures the production ConnectorTriggerControlPlane.
type ControlPlaneOptions struct {
	// Tenants provides live org MCP server configuration and tenancy state.
	Tenants TenantLookup
	// TenantsLoaded reports whether Tenants has been filled since the start, and
	// whether every org could be read then: until that is so, an org that is
	// missing there is unknown, not gone. nil: both.
	TenantsLoaded func() (loaded, complete bool)
	// Catalog supplies the cited manifest apps and providers with trigger specs.
	Catalog *manifest.Catalog
	// Index stores durable org membership and endpoint reverse lookups in Redis.
	Index ControlPlaneIndex
	// StateKeys are the persistent >=32-byte key-derivation inputs (current first).
	StateKeys []string
	// DeliveryBaseURL is the HTTPS base URL for signed outbound trigger deliveries
	// (derived from ControlPlane.URL or MCP.Django.BaseURL when https://).
	DeliveryBaseURL string
	// DeliverySigningSecret is the dedicated control-plane channel secret
	// (mcp.django.internal_token_secret / AGENTCC_MCP_DJANGO_SECRET) used to
	// derive HKDF-SHA256 signing keys for internal deliveries to DeliveryBaseURL.
	// When set, it must be at least 32 bytes and distinct from every admin token.
	DeliverySigningSecret string
	// AdminTokens returns the currently accepted admin bearer tokens.
	AdminTokens func() []string
	// TriggerAdminTokenDigests returns accepted lowercase 64-hex SHA-256 digests
	// of dedicated trigger-admin bearer tokens.
	TriggerAdminTokenDigests func() []string
	// Now optionally overrides the clock (defaults to time.Now().UTC()).
	Now func() time.Time
}

// ControlPlane is the production ConnectorTriggerControlPlane backed by live
// tenant configuration, the cited connector catalog, durable Redis indexes,
// and HKDF-SHA256 domain-separated signing/verification keys.
type ControlPlane struct {
	tenants                  TenantLookup
	tenantsLoaded            func() (loaded, complete bool)
	apps                     map[string]*manifest.App
	index                    ControlPlaneIndex
	deliveryBaseURL          string
	adminTokens              func() []string
	triggerAdminTokenDigests func() []string
	nowFn                    func() time.Time

	endpointIDKey             []byte
	vendorKeyMaster           []byte
	deliveryKeyMaster         []byte
	internalDeliveryKeyMaster []byte
	actorTokenKeys            [][]byte
}

// NewControlPlane validates opts and constructs a production ControlPlane.
func NewControlPlane(opts ControlPlaneOptions) (*ControlPlane, error) {
	if opts.Tenants == nil {
		return nil, errors.New("connector trigger control plane requires tenant store")
	}
	if opts.Catalog == nil {
		return nil, errors.New("connector trigger control plane requires connector catalog")
	}
	if opts.Index == nil {
		return nil, errors.New("connector trigger control plane requires durable index")
	}
	if len(opts.StateKeys) == 0 {
		return nil, errors.New("connector trigger control plane requires persistent state keys")
	}
	actorKeys := make([][]byte, 0, len(opts.StateKeys))
	for i, rawKey := range opts.StateKeys {
		if len(rawKey) < minControlPlaneKeyBytes {
			return nil, fmt.Errorf("connector trigger control plane state key %d is %d bytes; minimum is %d", i, len(rawKey), minControlPlaneKeyBytes)
		}
		ak, err := hkdf.Key(sha256.New, []byte(rawKey), []byte(actorScopeHKDFSalt), actorScopeHKDFInfo, 32)
		if err != nil {
			return nil, fmt.Errorf("connector trigger control plane actor key derivation: %w", err)
		}
		actorKeys = append(actorKeys, ak)
	}

	primaryKey := []byte(opts.StateKeys[0])
	endpointIDKey, err := hkdf.Key(sha256.New, primaryKey, []byte(endpointIDHKDFSalt), endpointIDHKDFInfo, 32)
	if err != nil {
		return nil, fmt.Errorf("connector trigger control plane endpoint key derivation: %w", err)
	}
	vendorKeyMaster, err := hkdf.Key(sha256.New, primaryKey, []byte(vendorKeyHKDFSalt), vendorKeyHKDFInfo, 32)
	if err != nil {
		return nil, fmt.Errorf("connector trigger control plane vendor key derivation: %w", err)
	}
	deliveryKeyMaster, err := hkdf.Key(sha256.New, primaryKey, []byte(deliveryKeyHKDFSalt), deliveryKeyHKDFInfo, 32)
	if err != nil {
		return nil, fmt.Errorf("connector trigger control plane delivery key derivation: %w", err)
	}

	var internalDeliveryKeyMaster []byte
	if rawSecret := strings.TrimSpace(opts.DeliverySigningSecret); rawSecret != "" {
		if len(rawSecret) < minControlPlaneKeyBytes {
			return nil, fmt.Errorf("connector trigger control plane delivery signing secret is %d bytes; minimum is %d", len(rawSecret), minControlPlaneKeyBytes)
		}
		if opts.AdminTokens != nil {
			for _, candidate := range opts.AdminTokens() {
				if candidate != "" && subtle.ConstantTimeCompare([]byte(rawSecret), []byte(candidate)) == 1 {
					return nil, errors.New("connector trigger control plane delivery signing secret must differ from admin tokens")
				}
			}
		}
		internalDeliveryKeyMaster, err = hkdf.Key(sha256.New, []byte(rawSecret), []byte(deliveryKeyHKDFSalt), deliveryKeyHKDFInfo, 32)
		if err != nil {
			return nil, fmt.Errorf("connector trigger control plane internal delivery key derivation: %w", err)
		}
	}

	deliveryBase := strings.TrimRight(strings.TrimSpace(opts.DeliveryBaseURL), "/")
	if deliveryBase != "" {
		if err := validateDeliveryBaseURL(deliveryBase); err != nil {
			return nil, err
		}
	}

	apps := make(map[string]*manifest.App, len(opts.Catalog.Apps))
	for _, app := range opts.Catalog.Apps {
		if app != nil && app.ID != "" {
			apps[app.ID] = app
		}
	}

	tenantsLoaded := opts.TenantsLoaded
	if tenantsLoaded == nil {
		tenantsLoaded = func() (bool, bool) { return true, true }
	}

	return &ControlPlane{
		tenants:                   opts.Tenants,
		tenantsLoaded:             tenantsLoaded,
		apps:                      apps,
		index:                     opts.Index,
		deliveryBaseURL:           deliveryBase,
		adminTokens:               opts.AdminTokens,
		triggerAdminTokenDigests:  opts.TriggerAdminTokenDigests,
		nowFn:                     opts.Now,
		endpointIDKey:             endpointIDKey,
		vendorKeyMaster:           vendorKeyMaster,
		deliveryKeyMaster:         deliveryKeyMaster,
		internalDeliveryKeyMaster: internalDeliveryKeyMaster,
		actorTokenKeys:            actorKeys,
	}, nil
}

// ValidateDeliveryBaseURL reports whether raw is an acceptable HTTPS base URL
// for signed outbound connector trigger deliveries.
func ValidateDeliveryBaseURL(raw string) error {
	return validateDeliveryBaseURL(strings.TrimRight(strings.TrimSpace(raw), "/"))
}

func validateDeliveryBaseURL(raw string) error {
	if raw == "" || len(raw) > 2048 || strings.TrimSpace(raw) != raw {
		return errors.New("connector trigger delivery base URL must be a non-empty https URL")
	}
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || strings.Contains(raw, "#") || u.Opaque != "" {
		return errors.New("connector trigger delivery base URL must be an https URL with no credentials, query, or fragment")
	}
	host := u.Hostname()
	ip := net.ParseIP(host)
	if netguard.IsMetadataHost(host) || strings.Contains(host, "%") || (ip != nil && !netguard.Classify(ip).Allowed(false)) {
		return errors.New("connector trigger delivery base URL host is refused")
	}
	return nil
}

func (c *ControlPlane) now() time.Time {
	if c != nil && c.nowFn != nil {
		return c.nowFn().UTC()
	}
	return time.Now().UTC()
}

func validSafeSegment(s string) bool {
	if !validID(s) || s == "." || s == ".." {
		return false
	}
	return !strings.ContainsAny(s, `/\?#%`)
}

func isWebhookEndpointID(id string) bool {
	return len(id) >= 26 && len(id) <= 256 && strings.Trim(id, "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") == ""
}

func lengthPrefixed(parts ...string) []byte {
	var total int
	for _, p := range parts {
		total += 4 + len(p)
	}
	out := make([]byte, 0, total)
	var size [4]byte
	for _, p := range parts {
		binary.BigEndian.PutUint32(size[:], uint32(len(p)))
		out = append(out, size[:]...)
		out = append(out, p...)
	}
	return out
}

type actorTokenPayload struct {
	Org   string `json:"org"`
	Agent string `json:"agent,omitempty"`
	Actor string `json:"actor"`
	Exp   int64  `json:"exp"`
}

// MintActorToken signs a short-lived control-plane actor assertion scoped to
// (org, agent, actor) for TriggerActorTokenHeader.
func MintActorToken(stateKey, org, agent, actor string, expiresAt time.Time) (string, error) {
	if len(stateKey) < minControlPlaneKeyBytes {
		return "", errors.New("actor token state key too short")
	}
	key, err := hkdf.Key(sha256.New, []byte(stateKey), []byte(actorScopeHKDFSalt), actorScopeHKDFInfo, 32)
	if err != nil {
		return "", err
	}
	return mintActorTokenWithKey(key, org, agent, actor, expiresAt)
}

// MintActorToken signs an actor assertion using the ControlPlane's primary key.
func (c *ControlPlane) MintActorToken(org, agent, actor string, expiresAt time.Time) (string, error) {
	if c == nil || len(c.actorTokenKeys) == 0 {
		return "", unavailable
	}
	return mintActorTokenWithKey(c.actorTokenKeys[0], org, agent, actor, expiresAt)
}

func mintActorTokenWithKey(key []byte, org, agent, actor string, expiresAt time.Time) (string, error) {
	if !validSafeSegment(org) || (agent != "" && !validSafeSegment(agent)) || !validID(actor) || expiresAt.IsZero() {
		return "", errors.New("invalid actor token scope")
	}
	raw, err := json.Marshal(actorTokenPayload{
		Org:   org,
		Agent: agent,
		Actor: actor,
		Exp:   expiresAt.UTC().Unix(),
	})
	if err != nil {
		return "", err
	}
	encoded := base64.RawURLEncoding.EncodeToString(raw)
	signingInput := "v1." + encoded
	mac := hmac.New(sha256.New, key)
	_, _ = mac.Write([]byte(signingInput))
	sig := base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
	return signingInput + "." + sig, nil
}

func (c *ControlPlane) verifyActorToken(token, org, agent string, now time.Time) (string, bool) {
	if len(token) == 0 || len(token) > maxActorTokenBytes {
		return "", false
	}
	rest, ok := strings.CutPrefix(token, "v1.")
	if !ok {
		return "", false
	}
	encodedPayload, encodedSig, ok := strings.Cut(rest, ".")
	if !ok || encodedPayload == "" || encodedSig == "" || strings.Contains(encodedSig, ".") {
		return "", false
	}
	sig, err := base64.RawURLEncoding.DecodeString(encodedSig)
	if err != nil || len(sig) != sha256.Size {
		return "", false
	}
	signingInput := "v1." + encodedPayload
	matched := false
	for _, key := range c.actorTokenKeys {
		mac := hmac.New(sha256.New, key)
		_, _ = mac.Write([]byte(signingInput))
		if hmac.Equal(sig, mac.Sum(nil)) {
			matched = true
			break
		}
	}
	if !matched {
		return "", false
	}
	raw, err := base64.RawURLEncoding.DecodeString(encodedPayload)
	if err != nil || len(raw) > maxActorTokenBytes {
		return "", false
	}
	var payload actorTokenPayload
	if err := decodeTrigger(raw, &payload); err != nil {
		return "", false
	}
	nowUnix := now.UTC().Unix()
	if payload.Org != org || payload.Agent != agent || !validID(payload.Actor) {
		return "", false
	}
	if payload.Exp <= nowUnix || payload.Exp > now.UTC().Add(maxActorTokenHorizon).Unix() {
		return "", false
	}
	return payload.Actor, true
}

func (c *ControlPlane) authorizeAdminRequest(r *http.Request) bool {
	if c == nil || r == nil {
		return false
	}
	token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if !ok || token == "" {
		return false
	}
	if c.adminTokens != nil {
		for _, candidate := range c.adminTokens() {
			if candidate != "" && subtle.ConstantTimeCompare([]byte(token), []byte(candidate)) == 1 {
				return true
			}
		}
	}
	if c.triggerAdminTokenDigests != nil {
		sum := sha256.Sum256([]byte(token))
		digest := hex.EncodeToString(sum[:])
		for _, want := range c.triggerAdminTokenDigests() {
			if want != "" && subtle.ConstantTimeCompare([]byte(digest), []byte(want)) == 1 {
				return true
			}
		}
	}
	return false
}

// AdminScope runs after admin authentication and enforces strict org tenancy,
// agent/connector path invariants, and signed control-plane actor assertions.
// Unsigned public actor headers are never read or trusted.
func (c *ControlPlane) AdminScope(_ context.Context, r *http.Request, org, agent, connector string) (Scope, error) {
	if c == nil || c.tenants == nil || !c.authorizeAdminRequest(r) {
		return Scope{}, notFound
	}
	if !validSafeSegment(org) {
		return Scope{}, notFound
	}
	if connector != "" {
		if agent != "" || !validID(connector) {
			return Scope{}, notFound
		}
	} else {
		if !validSafeSegment(agent) {
			return Scope{}, notFound
		}
	}

	orgCfg, err := c.settings(org)
	if err != nil {
		return Scope{}, err
	}
	if connector != "" {
		srv, ok := orgCfg.MCPServer(connector)
		if !ok || !srv.Enabled {
			return Scope{}, notFound
		}
	}

	actor := ""
	actorHeaders := r.Header.Values(TriggerActorTokenHeader)
	if len(actorHeaders) > 1 {
		return Scope{}, notFound
	}
	if len(actorHeaders) == 1 && actorHeaders[0] != "" {
		verified, ok := c.verifyActorToken(actorHeaders[0], org, agent, c.now())
		if !ok {
			return Scope{}, notFound
		}
		actor = verified
	}
	return Scope{Org: org, Agent: agent, Actor: actor}, nil
}

func parseCatalogRef(ref string) (appID, providerID, version string, ok bool) {
	ref = strings.TrimSpace(ref)
	if ref == "" {
		return "", "", "", false
	}
	app, rest, found := strings.Cut(ref, "/")
	if !found || app == "" || rest == "" {
		return "", "", "", false
	}
	provider, ver, hasVer := strings.Cut(rest, "@")
	if provider == "" || (hasVer && ver == "") {
		return "", "", "", false
	}
	return app, provider, ver, true
}

func majorVersion(v string) string {
	major, _, _ := strings.Cut(strings.TrimSpace(v), ".")
	return major
}

func (c *ControlPlane) lookupManifest(catalogRef string) (*manifest.App, *manifest.Provider, bool) {
	appID, providerID, version, ok := parseCatalogRef(catalogRef)
	if !ok {
		return nil, nil, false
	}
	app := c.apps[appID]
	if app == nil {
		return nil, nil, false
	}
	provider := app.Provider(providerID)
	if provider == nil || provider.App != appID || provider.Triggers == nil {
		return nil, nil, false
	}
	if version != "" && provider.Version != "" && majorVersion(provider.Version) != majorVersion(version) {
		return nil, nil, false
	}
	return app, provider, true
}

func (c *ControlPlane) adapterAuthorizer(appID string) func(manifest.TriggerEvent) bool {
	return func(ev manifest.TriggerEvent) bool {
		switch ev.Delivery {
		case "webhook":
			if ev.Signature.Scheme != "hmac-sha256" {
				return false
			}
			switch ev.Signature.Format {
			case "raw", "slack-v0", "stripe-v1", "twilio-sha1":
				return true
			default:
				return false
			}
		case "poll":
			return ev.Signature.Scheme == "none" && appID == "gmail" && ev.Event == "new_email"
		default:
			return false
		}
	}
}

type connectionState struct {
	personal bool
	owner    string
	active   bool
	account  string
}

func evaluateConnection(connector string, srv tenant.MCPServerSettings, actor string) (connectionState, error) {
	stateActive := srv.CredentialState == "" || srv.CredentialState == "active"
	switch srv.CredentialMode {
	case "shared":
		hasCred := validID(srv.Credential.CredentialID) ||
			srv.Credential.Revision > 0 ||
			srv.Credential.Secret != nil ||
			(srv.Auth != nil && srv.Auth.Type != "" && srv.Auth.Type != "none")
		account := "shared:" + connector
		if validID(srv.Credential.CredentialID) {
			account = srv.Credential.CredentialID
		}
		return connectionState{
			personal: false,
			owner:    "",
			active:   stateActive && hasCred,
			account:  account,
		}, nil
	case "per_user", "vendor_end_user":
		if !validID(actor) {
			return connectionState{}, notFound
		}
		return connectionState{
			personal: true,
			owner:    actor,
			active:   stateActive,
			account:  "user:" + actor,
		}, nil
	case "none", "":
		if srv.Auth != nil && srv.Auth.Type != "" && srv.Auth.Type != "none" {
			return connectionState{
				personal: false,
				owner:    "",
				active:   stateActive,
				account:  "shared:" + connector,
			}, nil
		}
		return connectionState{
			personal: false,
			owner:    "",
			active:   false,
			account:  "unconnected:" + connector,
		}, nil
	default:
		return connectionState{
			personal: false,
			owner:    "",
			active:   false,
			account:  "unsupported:" + connector,
		}, nil
	}
}

func computeKeyEpoch(appID, delivery string, srv tenant.MCPServerSettings, conn connectionState) string {
	// Match the Gmail poll target feed epoch derivation ("cred-<row.pk>") so
	// poll subscriptions match active poll targets across OAuth token refreshes
	// and rotate immediately on disconnect/reconnect.
	if delivery == "poll" && appID == "gmail" && !conn.personal && validID(srv.Credential.CredentialID) {
		return "cred-" + srv.Credential.CredentialID
	}
	if conn.personal {
		if srv.Credential.Revision > 0 {
			return fmt.Sprintf("user-%s-r%d", conn.owner, srv.Credential.Revision)
		}
		return "user-" + conn.owner
	}
	if srv.Credential.Revision > 0 {
		return fmt.Sprintf("cred-%s-r%d", conn.account, srv.Credential.Revision)
	}
	if validID(srv.Credential.CredentialID) {
		return "cred-" + srv.Credential.CredentialID
	}
	return "epoch-1"
}

func (c *ControlPlane) deriveWebhookEndpointID(org, account, connector, appID, providerID, keyEpoch, event string) string {
	mac := hmac.New(sha256.New, c.endpointIDKey)
	_, _ = mac.Write(lengthPrefixed(org, account, connector, appID, providerID, keyEpoch, event))
	sum := mac.Sum(nil)
	// 20 bytes (160 bits >= 128 bits) encoded as 32 uppercase base32 characters
	// matching triggerEndpointID's strict [A-Z2-7]{26,256} grammar.
	return base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(sum[:20])
}

func (c *ControlPlane) deliveryURL(org, agent string) string {
	if c.deliveryBaseURL == "" || !validSafeSegment(org) || !validSafeSegment(agent) {
		return ""
	}
	return c.deliveryBaseURL + "/agentcc/internal/connector-triggers/deliveries/" + url.PathEscape(org) + "/" + url.PathEscape(agent)
}

type endpointRecord struct {
	Org                string `json:"org"`
	Account            string `json:"account"`
	ConnectorID        string `json:"connector_id"`
	AppID              string `json:"app_id"`
	ManifestProviderID string `json:"manifest_provider_id"`
	KeyEpoch           string `json:"key_epoch"`
	Event              string `json:"event"`
	Personal           bool   `json:"personal,omitempty"`
	Owner              string `json:"owner,omitempty"`
}

// Resolve authorizes the org/agent/actor/connector binding from live tenant
// configuration and the cited connector catalog. Empty event/id is discovery.
func (c *ControlPlane) Resolve(ctx context.Context, scope Scope, connector, event, id string) (Binding, error) {
	if c == nil || c.tenants == nil || c.index == nil {
		return Binding{}, unavailable
	}
	if !validSafeSegment(scope.Org) || !validID(connector) {
		return Binding{}, notFound
	}
	if event != "" {
		if !validSafeSegment(scope.Agent) || !validID(event) || !validID(id) {
			return Binding{}, notFound
		}
	} else if scope.Agent != "" && !validSafeSegment(scope.Agent) {
		return Binding{}, notFound
	}

	orgCfg, err := c.settings(scope.Org)
	if err != nil {
		return Binding{}, err
	}
	srv, ok := orgCfg.MCPServer(connector)
	if !ok {
		return Binding{}, notFound
	}
	if !srv.Enabled {
		return Binding{}, switchedOff
	}

	app, provider, ok := c.lookupManifest(srv.CatalogRef)
	if !ok {
		return Binding{}, notFound
	}
	conn, err := evaluateConnection(connector, srv, scope.Actor)
	if err != nil {
		return Binding{}, err
	}

	adapterAuth := c.adapterAuthorizer(app.ID)
	b := Binding{
		Endpoint: Endpoint{
			Org:         scope.Org,
			Account:     conn.account,
			ConnectorID: connector,
			ProviderID:  app.ID,
			Event:       event,
		},
		Agent:             scope.Agent,
		Owner:             conn.owner,
		Personal:          conn.personal,
		Active:            conn.active,
		App:               app,
		Provider:          provider,
		AdapterAuthorized: adapterAuth,
	}
	if event == "" {
		return b, nil
	}

	events := manifest.TriggerEvents(app, provider, adapterAuth)
	var matched manifest.TriggerEvent
	found := false
	for _, ev := range events {
		if ev.Event == event {
			matched, found = ev, true
			break
		}
	}

	delivery := "webhook"
	if found {
		delivery = matched.Delivery
	}
	keyEpoch := computeKeyEpoch(app.ID, delivery, srv, conn)
	endpointID := ""
	if found && delivery == "poll" {
		endpointID = "poll-" + app.ID + "-" + conn.account
	} else {
		endpointID = c.deriveWebhookEndpointID(scope.Org, conn.account, connector, app.ID, provider.ID, keyEpoch, event)
	}

	b.Endpoint.ID = endpointID
	b.Endpoint.KeyEpoch = keyEpoch
	b.Destination = c.deliveryURL(scope.Org, scope.Agent)
	b.SecretRef = "trig-" + id

	if conn.active && found && b.Destination != "" {
		if err := c.index.RecordOrg(ctx, scope.Org); err != nil {
			return Binding{}, unavailable
		}
		if delivery == "webhook" {
			rec := endpointRecord{
				Org:                scope.Org,
				Account:            conn.account,
				ConnectorID:        connector,
				AppID:              app.ID,
				ManifestProviderID: provider.ID,
				KeyEpoch:           keyEpoch,
				Event:              event,
				Personal:           conn.personal,
				Owner:              conn.owner,
			}
			raw, err := json.Marshal(rec)
			if err != nil {
				return Binding{}, unavailable
			}
			if err := c.index.PutEndpoint(ctx, endpointID, raw); err != nil {
				return Binding{}, unavailable
			}
		}
	}
	return b, nil
}

// ConnectedApp is a connection of an org whose events can start an agent.
type ConnectedApp struct {
	ConnectorID string     `json:"connectorId"`
	Title       string     `json:"title"`
	Events      []AppEvent `json:"events"`
}

// AppEvent is one event of a ConnectedApp. Delivery is "poll" when the gateway
// fetches it, and "webhook" when the app has to send it here.
type AppEvent struct {
	EventDescriptor
	Delivery string `json:"delivery"`
}

// ConnectedApps runs after admin authentication, like AdminScope, and lists
// the connections of org that are signed in and have events, by their id. A
// personal connection is not among them: it belongs to one person, and the
// list is the org's. An org that has connected nothing, or has its apps
// switched off, has an empty list.
func (c *ControlPlane) ConnectedApps(ctx context.Context, r *http.Request, org string) ([]ConnectedApp, error) {
	if c == nil || c.tenants == nil {
		return nil, unavailable
	}
	if !c.authorizeAdminRequest(r) || !validSafeSegment(org) {
		return nil, notFound
	}
	out := []ConnectedApp{}
	cfg, err := c.settings(org)
	if errors.Is(err, notFound) {
		return out, nil
	}
	if err != nil {
		return nil, err
	}
	for _, id := range slices.Sorted(maps.Keys(cfg.MCP.Servers)) {
		b, err := c.Resolve(ctx, Scope{Org: org}, id, "", "")
		if errors.Is(err, notFound) {
			continue // Switched off, personal, or without events.
		}
		if err != nil {
			return nil, err
		}
		if !b.Active {
			continue
		}
		app := ConnectedApp{ConnectorID: id, Title: b.App.Name}
		for _, e := range manifest.TriggerEvents(b.App, b.Provider, b.AdapterAuthorized) {
			app.Events = append(app.Events, AppEvent{EventDescriptor{e.Event, e.Description, e.FilterSchema}, e.Delivery})
		}
		if len(app.Events) != 0 {
			out = append(out, app)
		}
	}
	return out, nil
}

// VendorVerificationKey returns the dedicated 32-byte vendor webhook HMAC key
// for ep, derived strictly from persistent control-plane state keys and never
// from upstream MCP credentials.
func (c *ControlPlane) VendorVerificationKey(ep Endpoint) ([]byte, error) {
	if c == nil || len(c.vendorKeyMaster) < minControlPlaneKeyBytes {
		return nil, unavailable
	}
	if !validSafeSegment(ep.Org) || !validID(ep.Account) || !validID(ep.ConnectorID) || !validID(ep.ProviderID) || !validID(ep.ID) || !validID(ep.KeyEpoch) || !validID(ep.Event) {
		return nil, notFound
	}
	info := string(lengthPrefixed(ep.Org, ep.Account, ep.ConnectorID, ep.ProviderID, ep.ID, ep.KeyEpoch, ep.Event))
	return hkdf.Key(sha256.New, c.vendorKeyMaster, []byte(vendorKeyHKDFSalt), info, 32)
}

// settings returns the settings of an org that uses connected apps. While they
// are not loaded, or the control plane could not build them, the answer is "try
// again": an event that waits is not given up for that.
func (c *ControlPlane) settings(org string) (*tenant.OrgConfig, error) {
	_, complete := c.tenantsLoaded() // Before the lookup: a load may end between the two.
	cfg := c.tenants.Get(org)
	if cfg.Unbuilt() || (cfg == nil && !complete) {
		return nil, unavailable
	}
	if cfg == nil || cfg.MCP == nil {
		return nil, notFound
	}
	if !cfg.MCP.Enabled {
		return nil, switchedOff
	}
	return cfg, nil
}

// ResolveEndpoint freshly authorizes endpointID against live tenant config and
// the cited connector catalog, returning its endpoint identity, vendor
// verification descriptor, and dedicated verification key.
func (c *ControlPlane) ResolveEndpoint(ctx context.Context, endpointID string) (Endpoint, Vendor, []byte, error) {
	if c == nil || c.tenants == nil || c.index == nil {
		return Endpoint{}, Vendor{}, nil, unavailable
	}
	if !isWebhookEndpointID(endpointID) {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	raw, err := c.index.GetEndpoint(ctx, endpointID)
	if err != nil {
		return Endpoint{}, Vendor{}, nil, unavailable
	}
	if len(raw) == 0 {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	var rec endpointRecord
	if err := decodeTrigger(raw, &rec); err != nil {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	if !validSafeSegment(rec.Org) || !validID(rec.Account) || !validID(rec.ConnectorID) || !validID(rec.AppID) || !validID(rec.ManifestProviderID) || !validID(rec.KeyEpoch) || !validID(rec.Event) {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	if rec.Personal && !validID(rec.Owner) {
		return Endpoint{}, Vendor{}, nil, notFound
	}

	orgCfg, err := c.settings(rec.Org)
	if err != nil {
		return Endpoint{}, Vendor{}, nil, err
	}
	srv, ok := orgCfg.MCPServer(rec.ConnectorID)
	if !ok || !srv.Enabled {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	app, provider, ok := c.lookupManifest(srv.CatalogRef)
	if !ok || app.ID != rec.AppID || provider.ID != rec.ManifestProviderID {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	conn, err := evaluateConnection(rec.ConnectorID, srv, rec.Owner)
	if err != nil || !conn.active || conn.personal != rec.Personal || conn.owner != rec.Owner || conn.account != rec.Account {
		return Endpoint{}, Vendor{}, nil, notFound
	}

	adapterAuth := c.adapterAuthorizer(app.ID)
	events := manifest.TriggerEvents(app, provider, adapterAuth)
	var matched manifest.TriggerEvent
	found := false
	for _, ev := range events {
		if ev.Event == rec.Event && ev.Delivery == "webhook" {
			matched, found = ev, true
			break
		}
	}
	if !found {
		return Endpoint{}, Vendor{}, nil, notFound
	}

	liveEpoch := computeKeyEpoch(app.ID, matched.Delivery, srv, conn)
	if liveEpoch != rec.KeyEpoch {
		return Endpoint{}, Vendor{}, nil, notFound
	}
	expectedID := c.deriveWebhookEndpointID(rec.Org, rec.Account, rec.ConnectorID, rec.AppID, rec.ManifestProviderID, rec.KeyEpoch, rec.Event)
	if subtle.ConstantTimeCompare([]byte(expectedID), []byte(endpointID)) != 1 {
		return Endpoint{}, Vendor{}, nil, notFound
	}

	ep := Endpoint{
		Org:         rec.Org,
		Account:     rec.Account,
		ConnectorID: rec.ConnectorID,
		ProviderID:  rec.AppID,
		ID:          endpointID,
		KeyEpoch:    rec.KeyEpoch,
		Event:       rec.Event,
	}
	vendor := vendorFromManifest(matched)
	key, err := c.VendorVerificationKey(ep)
	if err != nil {
		return Endpoint{}, Vendor{}, nil, unavailable
	}
	return ep, vendor, key, nil
}

func vendorFromManifest(ev manifest.TriggerEvent) Vendor {
	prefix := ""
	if ev.Signature.Prefix != nil {
		prefix = *ev.Signature.Prefix
	}
	return Vendor{
		Scheme:            ev.Signature.Scheme,
		Header:            ev.Signature.Header,
		Prefix:            prefix,
		Format:            ev.Signature.Format,
		Encoding:          ev.Signature.Encoding,
		Event:             ev.Event,
		IdentitySource:    ev.Payload.IdentitySource,
		EventIDPointer:    ev.Payload.EventIDPointer,
		EventTypePointer:  ev.Payload.EventTypePointer,
		OccurredAtPointer: ev.Payload.OccurredAtPointer,
		EventIDHeader:     ev.Payload.EventIDHeader,
		EventTypeHeader:   ev.Payload.EventTypeHeader,
	}
}

// SigningKey derives the dedicated 32-byte outbound delivery HMAC signing key
// for an active, tenant-authorized binding.
func (c *ControlPlane) SigningKey(_ context.Context, b Binding) ([]byte, error) {
	if c == nil || c.tenants == nil || len(c.deliveryKeyMaster) < minControlPlaneKeyBytes {
		return nil, unavailable
	}
	if !b.Active ||
		!validSafeSegment(b.Endpoint.Org) ||
		!validSafeSegment(b.Agent) ||
		!validID(b.Endpoint.Account) ||
		!validID(b.Endpoint.ConnectorID) ||
		!validID(b.Endpoint.ProviderID) ||
		!validID(b.Endpoint.ID) ||
		!validID(b.Endpoint.KeyEpoch) ||
		!validID(b.Endpoint.Event) ||
		!validID(b.SecretRef) ||
		!strings.HasPrefix(b.Destination, "https://") {
		return nil, notFound
	}
	if b.Personal && !validID(b.Owner) {
		return nil, notFound
	}

	orgCfg, err := c.settings(b.Endpoint.Org)
	if err != nil {
		return nil, err
	}
	srv, ok := orgCfg.MCPServer(b.Endpoint.ConnectorID)
	if !ok || !srv.Enabled {
		return nil, notFound
	}
	conn, err := evaluateConnection(b.Endpoint.ConnectorID, srv, b.Owner)
	if err != nil || !conn.active || conn.personal != b.Personal || conn.owner != b.Owner || conn.account != b.Endpoint.Account {
		return nil, notFound
	}

	if len(c.internalDeliveryKeyMaster) >= minControlPlaneKeyBytes && c.deliveryBaseURL != "" && b.Destination == c.deliveryURL(b.Endpoint.Org, b.Agent) {
		info := string(lengthPrefixed(
			b.Endpoint.Org,
			b.Agent,
			b.SecretRef,
		))
		return hkdf.Key(sha256.New, c.internalDeliveryKeyMaster, []byte(deliveryKeyHKDFSalt), info, 32)
	}
	info := string(lengthPrefixed(
		b.Endpoint.Org,
		b.Agent,
		b.Endpoint.ConnectorID,
		b.Endpoint.ID,
		b.Endpoint.KeyEpoch,
		b.SecretRef,
		b.Destination,
	))
	return hkdf.Key(sha256.New, c.deliveryKeyMaster, []byte(deliveryKeyHKDFSalt), info, 32)
}

// Organizations returns the sorted union of orgs currently in tenant config
// and orgs recorded in durable Redis trigger state, ensuring delivery workers
// still visit orgs with queued jobs even after connection or org revocation.
// It names none until the settings are loaded: an attempt before that would
// use up a time at which a waiting event is sent.
func (c *ControlPlane) Organizations(ctx context.Context) ([]string, error) {
	if c == nil || c.tenants == nil || c.index == nil {
		return nil, unavailable
	}
	if loaded, _ := c.tenantsLoaded(); !loaded {
		return nil, unavailable
	}
	persisted, err := c.index.ListOrgs(ctx)
	if err != nil {
		return nil, unavailable
	}
	seen := make(map[string]struct{}, len(persisted))
	for _, org := range persisted {
		if validID(org) {
			seen[org] = struct{}{}
		}
	}
	for org := range c.tenants.GetAll() {
		if validID(org) {
			seen[org] = struct{}{}
		}
	}
	out := make([]string, 0, len(seen))
	for org := range seen {
		out = append(out, org)
	}
	sort.Strings(out)
	return out, nil
}
