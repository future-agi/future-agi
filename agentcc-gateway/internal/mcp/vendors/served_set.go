package vendors

import (
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// declaredOAuthPilots are the rest providers outside the Google and Microsoft
// client groups that sign each person in with the OAuth their record declares:
// app id to provider id. The pair is pinned, so no other record of the app, and
// no other app, is admitted by declaring the same fields.
var declaredOAuthPilots = map[string]string{
	"discord":    "oauth",
	"linkedin":   "futureagi-rest",
	"outreach":   "futureagi-rest",
	"quickbooks": "futureagi-rest",
	"reddit":     "futureagi-rest",
	"salesloft":  "futureagi-rest",
	"spotify":    "futureagi-rest",
	"zoho-crm":   "futureagi-rest",
	"zoho-desk":  "futureagi-rest",
}

// declaredOAuthProvider reports whether p is a declaredOAuthPilots record in
// the shape the runtime serves: FutureAGI's own rest provider, OAuth 2 with
// PKCE in the app's own client group, signing in each person.
func declaredOAuthProvider(p *manifest.Provider) bool {
	return p != nil && p.ID != "" && declaredOAuthPilots[p.App] == p.ID &&
		p.Kind == manifest.KindREST && p.Publisher == "futureagi" &&
		p.Auth.Kind == manifest.AuthOAuth2 && p.Auth.OAuth2 != nil &&
		(p.Auth.OAuth2.PKCE || (p.App == "linkedin" && p.Auth.OAuth2.ClientAuth == "body")) &&
		(p.Auth.OAuth2.ClientGroup == "" || p.Auth.OAuth2.ClientGroup == p.App) &&
		k2ClientSource(p) != "" && slices.Contains(p.AccountModes, "user") &&
		p.Tools.Source == manifest.ToolsOperations && len(p.AllTools()) > 0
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

// platformClientPilots are the futureagi-rest records that may be served with
// FutureAGI's own OAuth client: app id to the client group whose client it is.
// The pair is pinned, so any other record, and one of these apps in another
// client group, does not understand the "platform" source: a declaration naming
// it is invalid and the record is refused like any other unknown declaration.
//
// Whether a Microsoft connection is open at all is the control plane's decision
// (MICROSOFT_CONNECT_ENABLED): with it off, no Microsoft sign-in starts and no
// Microsoft token is handed to the gateway, whatever this list admits.
var platformClientPilots = map[string]string{
	"gmail": "google", "google-calendar": "google", "google-docs": "google",
	"google-drive": "google", "google-sheets": "google", "google-slides": "google",
	"google-admin": "google", "google-chat": "google", "google-contacts": "google",
	"google-forms": "google", "google-meet": "google", "google-tasks": "google",
	"gcp-gcs": "google", "gcp-pubsub": "google", "youtube": "google",

	"microsoft-excel": "microsoft", "microsoft-onedrive": "microsoft",
	"microsoft-onenote": "microsoft", "microsoft-outlook": "microsoft",
	"microsoft-planner": "microsoft", "microsoft-sharepoint": "microsoft",
	"microsoft-teams": "microsoft", "microsoft-todo": "microsoft",
	"azure-devops": "microsoft",
}

// platformClientPilot reports whether p may name the "platform" source.
func platformClientPilot(p *manifest.Provider) bool {
	if pinned := declaredOAuthPilots[p.App]; pinned != "" && pinned == p.ID {
		return true
	}
	group := platformClientPilots[p.App]
	return group != "" && p.ID == k2Provider && p.Auth.OAuth2.ClientGroup == group
}

// providerClientSource requires an explicit, wholly understood declaration
// on this exact provider record. Unknown entries invalidate the declaration,
// including when accompanied by an otherwise supported source.
func providerClientSource(p *manifest.Provider, source string) bool {
	if p == nil || p.Auth.OAuth2 == nil || (source != "org" && source != "platform") {
		return false
	}
	found := false
	for _, declared := range p.Auth.OAuth2.ClientSources {
		if declared != "org" && declared != "platform" {
			return false
		}
		if declared == "platform" && !platformClientPilot(p) {
			return false
		}
		if declared == source {
			found = true
		}
	}
	return found
}
