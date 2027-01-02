package vendors

import (
	"encoding/json"
	"log/slog"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/restmcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// ClientAdmission is the only K2 admission policy. It is a pure function of the
// request and of the catalog record as it is at the call: no verdict and no
// copy of a record is kept, so nothing decided earlier authorises a later use.
// Tenancy asks it at entry construction, at every credential lookup and before
// every send. The catalog is the build's embedded one, not a caller argument or
// an operator-directory override.
type ClientAdmission struct {
	runtime               string
	connectorsRuntimeAddr string
	catalog               *manifest.Catalog
}

// NewClientAdmission makes no client and reads no credentials. Empty runtime is
// intentionally valid: every K2 entry then records a not-available refusal.
func NewClientAdmission(cat *manifest.Catalog, runtime string) (*ClientAdmission, error) {
	if runtime != "" {
		var err error
		if runtime, err = runtimeBase(runtime); err != nil {
			return nil, err
		}
	}
	return &ClientAdmission{runtime: runtime, catalog: cat}, nil
}

// WithConnectorsRuntime adds the egress guard's validated connectors runtime
// address to the inventory policy, without changing K2 credential admission.
func (a *ClientAdmission) WithConnectorsRuntime(addr string) *ClientAdmission {
	copy := *a
	copy.connectorsRuntimeAddr = addr
	return &copy
}

// provider is the record a reference names, read from the catalog now: the
// shipped record of the app and provider whose major version is the
// reference's, else nil. A reference saved against an older patch or minor
// still names the shipped record, as Django's provider_record and
// credtemplate read it; another major version names nothing.
const managedProvider = "managed"

func (a *ClientAdmission) provider(ref string) (*manifest.App, *manifest.Provider) {
	app, _, _ := strings.Cut(ref, "/")
	if pinned := declaredOAuthPilots[app]; pinned != "" {
		if a, p := a.providerNamed(ref, pinned); p != nil {
			return a, p
		}
	}
	return a.providerNamed(ref, k2Provider)
}

func (a *ClientAdmission) providerNamed(ref, wantID string) (*manifest.App, *manifest.Provider) {
	if a.catalog == nil {
		return nil, nil
	}
	app, rest, _ := strings.Cut(ref, "/")
	id, version, _ := strings.Cut(rest, "@")
	if id != wantID || version == "" {
		return nil, nil
	}
	for _, candidate := range a.catalog.Apps {
		if candidate == nil || candidate.ID != app {
			continue
		}
		if p := candidate.Provider(wantID); p != nil && p.App == app && majorVersion(p.Version) == majorVersion(version) {
			return candidate, p
		}
	}
	return nil, nil
}

// restRuntimeProvider resolves any shipped FutureAGI-hosted REST provider
// served by agentcc-connectors: futureagi-rest, a declaredOAuthPilots provider,
// or the platform-managed sibling (id == "managed", auth.kind == "managed_vendor").
func (a *ClientAdmission) restRuntimeProvider(ref string) (*manifest.App, *manifest.Provider) {
	if app, prov := a.provider(ref); prov != nil {
		return app, prov
	}
	app, prov := a.providerNamed(ref, managedProvider)
	if prov != nil && prov.Auth.Kind == manifest.AuthManagedVendor {
		return app, prov
	}
	return nil, nil
}

// majorVersion is the part of a version before its first dot.
func majorVersion(version string) string {
	major, _, _ := strings.Cut(version, ".")
	return major
}

// RuntimeEndpoint reports whether a server added from catalogRef at url is the
// catalog's own connectors-runtime call: the shipped runtime provider
// (restRuntimeProvider) of a futureagi-published app, at exactly http://<addr>/<app>/mcp. Only then may
// the gateway dial the runtime at addr (mcp.egress.connectors_runtime) for that
// server. Like the admission it keeps no answer: it reads the catalog now.
func (a *ClientAdmission) RuntimeEndpoint(catalogRef, url, addr string) bool {
	if a == nil || addr == "" || catalogRef == "" {
		return false
	}
	_, p := a.restRuntimeProvider(catalogRef)
	return runtimeEndpoint(p, url, addr)
}

func runtimeProvider(p *manifest.Provider) bool {
	if p == nil || p.Publisher != "futureagi" || p.Kind != manifest.KindREST {
		return false
	}
	return p.ID == k2Provider || declaredOAuthProvider(p) || (p.ID == managedProvider && p.Auth.Kind == manifest.AuthManagedVendor)
}

func runtimeEndpoint(p *manifest.Provider, url, addr string) bool {
	return addr != "" && runtimeProvider(p) && url == "http://"+addr+"/"+p.App+"/mcp"
}

// connectionEnabled requires the catalog owner's declaration: schema version 1,
// enabled, and exactly the connect, list_tools and invoke operations.
func connectionEnabled(p *manifest.Provider) bool {
	if p == nil || p.XGateway == nil || p.XGateway.ConnectionEnablement == nil {
		return false
	}
	e := p.XGateway.ConnectionEnablement
	return e.SchemaVersion == 1 && e.Enabled && len(e.Operations) == 3 &&
		slices.Contains(e.Operations, "connect") && slices.Contains(e.Operations, "list_tools") && slices.Contains(e.Operations, "invoke")
}

// inventory is the provider's tool list as the catalog declares it, so a
// refused server still shows its tools, as not available, without discovery.
func inventory(p *manifest.Provider) []mcp.Tool {
	var tools []mcp.Tool
	for _, tool := range p.AllTools() {
		raw, err := json.Marshal(tool)
		if err != nil {
			continue
		}
		var definition mcp.Tool
		if json.Unmarshal(raw, &definition) == nil {
			tools = append(tools, definition)
		}
	}
	return tools
}

// runtimeInventory uses the same definition as live discovery and the add
// probe. Falling back to the manifest here would seed a different revision
// until the shared connection, or this user's discovery, has succeeded.
func runtimeInventory(app *manifest.App, p *manifest.Provider) []mcp.Tool {
	listed, err := restmcp.ListedTools(app, p)
	if err != nil {
		slog.Warn("mcp could not compile connectors runtime inventory", "app", p.App, "provider", p.ID)
		return nil
	}
	tools := make([]mcp.Tool, 0, len(listed))
	for _, raw := range listed {
		var tool mcp.Tool
		if json.Unmarshal(raw, &tool) == nil {
			tools = append(tools, tool)
		}
	}
	return tools
}

// AdmitClient is the single K2 decision, evaluated from the current catalog
// record (auth.oauth2.clientSources, connectionEnablement), the current binding
// (catalog_ref, URL, posture). A server bound to K2 now,
// or that was when its client was built, is governed here; any other server is
// untouched. A client whose binding (catalog_ref or URL) has changed since it
// was built is refused, whatever else the new binding would allow.
func (a *ClientAdmission) AdmitClient(request mcp.ClientAdmissionRequest) mcp.ClientAdmission {
	app, k2 := k2App(request.CatalogRef)
	boundK2 := false
	if request.Bound != nil {
		_, boundK2 = k2App(request.Bound.CatalogRef)
	}
	if !k2 && !boundK2 {
		return mcp.ClientAdmission{}
	}
	record, p := a.provider(request.CatalogRef)
	reason := ""
	switch {
	case a.runtime == "":
		reason = "runtime_unavailable"
	case !k2:
		reason = "binding_changed"
	case sharedKeyApp(p) && !connectionEnabled(p):
		// An API-key app is served only once its record says so, as an
		// OAuth app is: a shared key alone admits nothing.
		reason = "connection_disabled"
	case sharedKeyApp(p):
		// An API-key app has no OAuth client: its credential is the org's
		// stored key, so the posture is what admits it, and only that.
		reason = sharedKeyReason(request, app, a.runtime)
	case noAuthApp(p) && !connectionEnabled(p):
		reason = "connection_disabled"
	case noAuthApp(p):
		reason = noAuthReason(request, app, a.runtime)
	case k2ClientSource(p) == "":
		reason = "client_source_unavailable"
	case !connectionEnabled(p):
		reason = "connection_disabled"
	case !googleProvider(p) && !microsoftProvider(p) && !declaredOAuthProvider(p):
		reason = "provider_unavailable"
	case request.OrgID == "" || request.CredentialMode != "per_user" || request.SharedOAuth || request.Managed || request.Builtin || request.InlineAuth || request.PushedSecret:
		reason = "posture_unavailable"
	case request.URL != a.runtime+"/"+app+"/mcp":
		reason = "endpoint_unavailable"
	case request.Bound != nil && (request.Bound.CatalogRef != request.CatalogRef || request.Bound.URL != request.URL):
		reason = "binding_changed"
	}
	var out mcp.ClientAdmission
	if request.Inventory && p != nil {
		// Either an exact scoped egress endpoint or an admitted K2 runtime
		// binding. No remote listing participates in this decision.
		if runtimeEndpoint(p, request.URL, a.connectorsRuntimeAddr) || (reason == "" && runtimeProvider(p)) {
			out.Tools = runtimeInventory(record, p)
		} else {
			out.Tools = inventory(p)
		}
	}
	if reason != "" {
		out.Denial = k2Refusal(reason, microsoftConnector(app, p))
		if source := k2ClientSource(p); source != "" {
			out.Denial.Metadata.(map[string]any)["client_source"] = source
		}
	}
	return out
}

// sharedKeyApp reports whether a provider record is a REST connector whose
// credential is one API key the org stores, with no OAuth declaration at all.
// Such a record, once its connection is enabled, is admitted by its shared
// credential (sharedKeyReason); a record that declares any OAuth is judged by
// its client source as before.
func sharedKeyApp(p *manifest.Provider) bool {
	return p != nil && p.Kind == manifest.KindREST && p.Auth.Kind == manifest.AuthAPIKey && p.Auth.OAuth2 == nil
}

// sharedKeyReason is the refusal for a shared API-key app, or "" to admit it:
// the org's own stored key (credential mode shared) on a server the org
// added from the catalog, at the runtime's endpoint for the app, with its
// binding unchanged. A per-user, absent, inline, managed or built-in
// credential is no posture to admit.
func sharedKeyReason(request mcp.ClientAdmissionRequest, app, runtime string) string {
	switch {
	case request.OrgID == "" || request.CredentialMode != "shared" || request.SharedOAuth || request.Managed || request.Builtin || request.InlineAuth:
		return "posture_unavailable"
	case request.URL != runtime+"/"+app+"/mcp":
		return "endpoint_unavailable"
	case request.Bound != nil && (request.Bound.CatalogRef != request.CatalogRef || request.Bound.URL != request.URL):
		return "binding_changed"
	}
	return ""
}

// noAuthApp reports whether a provider record is a zero-auth public REST
// connector with no OAuth declaration. Once enabled, it requires no stored
// credential and is bound to its runtime endpoint.
func noAuthApp(p *manifest.Provider) bool {
	return p != nil && p.Kind == manifest.KindREST && p.Auth.Kind == manifest.AuthNone && p.Auth.OAuth2 == nil
}

func noAuthReason(request mcp.ClientAdmissionRequest, app, runtime string) string {
	switch {
	case request.OrgID == "" || (request.CredentialMode != "" && request.CredentialMode != "none" && request.CredentialMode != "shared") || request.SharedOAuth || request.Managed || request.Builtin || request.InlineAuth || request.PushedSecret:
		return "posture_unavailable"
	case request.URL != runtime+"/"+app+"/mcp":
		return "endpoint_unavailable"
	case request.Bound != nil && (request.Bound.CatalogRef != request.CatalogRef || request.Bound.URL != request.URL):
		return "binding_changed"
	}
	return ""
}

// The refusal's sentences are the control plane's own for the same states:
// Microsoft's hold, and a catalogue connector the gateway does not serve yet.
const (
	microsoftComingSoonMessage = "Microsoft connections are not available in this release."
	appComingSoonMessage       = "Connections to this app are not available in this release."
)

// microsoftConnector reports whether a catalogue reference names a Microsoft
// connector as the control plane's hold reads one: its app is "microsoft",
// "microsoft-<name>" or "azure-devops", or its provider record (nil when the catalog holds no
// such record) is in Microsoft's client group.
func microsoftConnector(app string, p *manifest.Provider) bool {
	if app == "microsoft" || app == "azure-devops" || strings.HasPrefix(app, "microsoft-") {
		return true
	}
	return p != nil && p.Auth.OAuth2 != nil && p.Auth.OAuth2.ClientGroup == "microsoft"
}

// k2Refusal refuses every tool of a connector the gateway does not serve now:
// no credential is read and the call is not made (CredentialUnavailable's code
// and type). Its text is the plain sentence for a Microsoft connector or any
// other app; metadata says which rule refused it, in words a caller may read.
func k2Refusal(reason string, microsoft bool) *mcp.Denial {
	d := mcp.CredentialUnavailable()
	d.Message = appComingSoonMessage
	if microsoft {
		d.Message = microsoftComingSoonMessage
	}
	// "org" when no record declares a source: the organization's client is
	// the only source K2 ever falls back to.
	d.Metadata = map[string]any{"state": "coming_soon", "reason": reason, "client_source": "org"}
	return d
}

// resolveConstructed asks the pool's gate, which evaluates the one policy now,
// and only then delegates the credential operation. It has no runtime, catalog
// or posture policy of its own and keeps no answer. A synthetic/foreign pool
// without the gate fails closed.
func resolveConstructed(base mcp.CredentialResolver, cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
	if cc == nil {
		return nil, mcp.CredentialUnavailable()
	}
	pool := mcp.TenantPoolOf(cc)
	if admitted, ok := pool.(mcp.ClientAdmissionPool); ok {
		if d := admitted.ClientAdmission(cc.Upstream.ServerID); d != nil {
			return nil, d
		}
	} else if ref, k2 := k2Reference(cc); k2 {
		app, _ := k2App(ref)
		return nil, k2Refusal("construction_unavailable", microsoftConnector(app, nil))
	}
	if base == nil {
		return nil, nil
	}
	return base.Resolve(cc)
}
