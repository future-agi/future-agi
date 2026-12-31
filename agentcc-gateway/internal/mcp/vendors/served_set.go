package vendors

import (
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// declaredOAuthPilots are the rest providers outside the Google and Microsoft
// client groups that sign each person in with the OAuth their record declares:
// app id to provider id. The pair is pinned, so no other record of the app, and
// no other app, is admitted by declaring the same fields.
var declaredOAuthPilots = map[string]string{"discord": "oauth", "linkedin": "futureagi-rest", "spotify": "futureagi-rest"}

// declaredOAuthProvider reports whether p is a declaredOAuthPilots record in
// the shape the runtime serves. LinkedIn is the sole explicit PKCE exception:
// its confidential token endpoint rejects code_verifier when client_secret is
// sent in the body, so its manifest sets pkce=false. Every other pilot keeps
// the PKCE requirement.
func declaredOAuthProvider(p *manifest.Provider) bool {
	if p == nil || p.ID == "" || declaredOAuthPilots[p.App] != p.ID ||
		p.Kind != manifest.KindREST || p.Publisher != "futureagi" ||
		p.Auth.Kind != manifest.AuthOAuth2 || p.Auth.OAuth2 == nil ||
		(p.Auth.OAuth2.ClientGroup != "" && p.Auth.OAuth2.ClientGroup != p.App) ||
		k2ClientSource(p) == "" || !slices.Contains(p.AccountModes, "user") ||
		p.Tools.Source != manifest.ToolsOperations || len(p.AllTools()) == 0 {
		return false
	}
	return p.Auth.OAuth2.PKCE || (p.App == "linkedin" && p.Auth.OAuth2.ClientAuth == "body")
}

// k2ClientSource names only declared sources; tokens come from the backend.
func k2ClientSource(p *manifest.Provider) string {
	if providerClientSource(p, "org") {
		if providerClientSource(p, "platform") {
			return "org+platform"
		}
		return "org"
	}
	if providerClientSource(p, "platform") {
		return "platform"
	}
	return ""
}

// providerClientSource requires an explicit, wholly understood declaration
// on this exact provider record. Unknown entries invalidate the declaration,
// including when accompanied by an otherwise supported source.
// googlePlatformPilots are the connector records that may be served with a
// platform-held client. Any other record, Microsoft and google-meet included,
// does not understand the "platform" source: a declaration naming it is
// invalid and the record is refused like any other unknown declaration.
var googlePlatformPilots = map[string]bool{
	"gmail": true, "google-calendar": true, "google-docs": true,
	"google-drive": true, "google-sheets": true, "google-slides": true, "youtube": true,
}

func providerClientSource(p *manifest.Provider, source string) bool {
	if p == nil || p.Auth.OAuth2 == nil || (source != "org" && source != "platform") {
		return false
	}
	found := false
	for _, declared := range p.Auth.OAuth2.ClientSources {
		if declared != "org" && declared != "platform" {
			return false
		}
		if declared == "platform" && !googlePlatformPilots[p.App] && declaredOAuthPilots[p.App] != p.ID {
			return false
		}
		if declared == source {
			found = true
		}
	}
	return found
}
