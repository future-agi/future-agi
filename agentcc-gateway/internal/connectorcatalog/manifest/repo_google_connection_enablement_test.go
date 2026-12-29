package manifest

import (
	"os"
	"slices"
	"testing"
)

// The Google REST pilots are admitted for connect, list_tools and invoke; the
// Microsoft pilots declare no enablement.
func TestRepoGoogleRESTProvidersDeclareConnectionEnablement(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, appID := range []string{
		"gmail", "google-calendar", "google-docs",
		"google-drive", "google-sheets", "google-slides",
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
	for _, appID := range []string{"microsoft-outlook", "microsoft-teams"} {
		t.Run(appID+"/futureagi-rest", func(t *testing.T) {
			p := cat.App(appID).Provider("futureagi-rest")
			if p != nil && p.XGateway != nil && p.XGateway.ConnectionEnablement != nil {
				t.Errorf("%s declares connectionEnablement; Microsoft stays held", appID)
			}
		})
	}
}
