package vendors

import (
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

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
	"google-drive": true, "google-sheets": true, "google-slides": true,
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
		if declared == "platform" && !googlePlatformPilots[p.App] {
			return false
		}
		if declared == source {
			found = true
		}
	}
	return found
}
