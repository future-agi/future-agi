package manifest

import (
	"os"
	"slices"
	"testing"
)

// The Google and Microsoft REST pilots are admitted for connect, list_tools and
// invoke. Whether a Microsoft sign-in is open is the control plane's
// MICROSOFT_CONNECT_ENABLED, not the record's.
func TestRepoGoogleAndMicrosoftRESTProvidersDeclareConnectionEnablement(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, appID := range []string{
		"gmail", "google-calendar", "google-docs",
		"google-drive", "google-sheets", "google-slides",
		"google-admin", "google-chat", "google-contacts", "google-forms",
		"google-meet", "google-tasks", "gcp-gcs", "gcp-pubsub",
		"microsoft-excel", "microsoft-onedrive", "microsoft-onenote",
		"microsoft-outlook", "microsoft-planner", "microsoft-sharepoint",
		"microsoft-teams", "microsoft-todo", "azure-devops",
	} {
		t.Run(appID+"/futureagi-rest", func(t *testing.T) {
			p := cat.App(appID).Provider("futureagi-rest")
			if p == nil || p.XGateway == nil || p.XGateway.ConnectionEnablement == nil {
				t.Fatalf("%s futureagi-rest declares no x-gateway.connectionEnablement", appID)
			}
			e := p.XGateway.ConnectionEnablement
			if e.SchemaVersion != 1 || !e.Enabled ||
				!slices.Equal(e.Operations, []string{"connect", "list_tools", "invoke"}) {
				t.Errorf("connectionEnablement = %+v; want v1 enabled [connect list_tools invoke]", *e)
			}
		})
	}
}
