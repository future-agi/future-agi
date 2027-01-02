// Package catalogparts reads the credential parts a connector-manifest/v1
// catalog (the loaded *manifest.Catalog) declares, as credtemplate's
// Catalog. It is apart from credtemplate so that credtemplate imports only
// the standard library.
package catalogparts

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// FromManifest is c as a credtemplate.Catalog; nil gives nil, so a gateway
// with no catalog loaded refuses every catalog_ref (credtemplate
// ForCatalogSecret).
func FromManifest(c *manifest.Catalog) credtemplate.Catalog {
	if c == nil {
		return nil
	}
	return manifestCatalog{c: c}
}

type manifestCatalog struct {
	c *manifest.Catalog
}

// CredentialParts returns the provider's version and auth.credentialParts.
func (m manifestCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	a := m.c.App(app)
	if a == nil {
		return "", nil, false
	}
	p := a.Provider(provider)
	if p == nil {
		return "", nil, false
	}
	parts := make([]credtemplate.Declared, len(p.Auth.CredentialParts))
	for i, cp := range p.Auth.CredentialParts {
		parts[i] = credtemplate.Declared{
			In: credtemplate.In(cp.In), Name: cp.Name, Secret: cp.Secret, Value: cp.Value, Prefix: cp.Prefix,
			Scheme: cp.Scheme, BasicPassword: cp.BasicPassword, Customer: cp.Source == "customer",
			Host: hostRule(cp),
		}
	}
	return p.Version, parts, true
}

// hostRule is the vendor domains and ports of a host selector part, nil for
// any other part.
func hostRule(cp manifest.CredentialPart) *credtemplate.HostRule {
	if cp.Kind != "host_selector" {
		return nil
	}
	return &credtemplate.HostRule{
		Hosts:      cp.Hosts,
		Ports:      cp.Ports,
		SelfHosted: cp.HostMatch == "self_hosted",
	}
}

// ProviderKind returns the provider's manifest kind (e.g. "vendor_mcp", "rest"),
// or "" when the catalog does not have it.
func (m manifestCatalog) ProviderKind(app, provider string) string {
	a := m.c.App(app)
	if a == nil {
		return ""
	}
	p := a.Provider(provider)
	if p == nil {
		return ""
	}
	return p.Kind
}

// VerifyTool is the tool the REST provider declares for checking a key
// (auth.verify.tool), or "" when it declares none, is of another kind, or the
// catalog does not have it. A hosted server's own listing answers for its key.
func (m manifestCatalog) VerifyTool(app, provider string) string {
	a := m.c.App(app)
	if a == nil {
		return ""
	}
	p := a.Provider(provider)
	if p == nil || p.Kind != "rest" || p.Auth.Verify == nil {
		return ""
	}
	return p.Auth.Verify.Tool
}

// VerifyArguments are the fixed arguments the REST provider's verify tool is
// called with (auth.verify.arguments), or nil when it gives none or VerifyTool
// gives no tool.
func (m manifestCatalog) VerifyArguments(app, provider string) json.RawMessage {
	if m.VerifyTool(app, provider) == "" {
		return nil
	}
	return m.c.App(app).Provider(provider).Auth.Verify.Arguments
}
