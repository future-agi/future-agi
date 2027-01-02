package manifest

import (
	"os"
	"slices"
	"testing"
)

// Client-source admission is separate from connection enablement, which the
// records declare in repo_google_connection_enablement_test.go.
func TestRepoGoogleRESTProvidersDeclareOrgAndPlatformClients(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, appID := range []string{
		"gmail",
		"google-calendar",
		"google-docs",
		"google-drive",
		"google-sheets",
		"google-slides",
	} {
		t.Run(appID+"/futureagi-rest", func(t *testing.T) {
			app := cat.App(appID)
			if app == nil {
				t.Fatalf("no app %s", appID)
			}
			p := app.Provider("futureagi-rest")
			if p == nil {
				t.Fatalf("app %s has no provider futureagi-rest", appID)
			}
			if p.Kind != "rest" || p.Publisher != "futureagi" || p.Auth.Kind != "oauth2" {
				t.Fatalf("kind %s publisher %s auth %s; want rest futureagi oauth2",
					p.Kind, p.Publisher, p.Auth.Kind)
			}
			if p.Auth.OAuth2 == nil {
				t.Fatal("futureagi-rest has no OAuth 2 declaration")
			}
			if got := p.Auth.OAuth2.ClientSources; !slices.Equal(got, []string{"org", "platform"}) {
				t.Errorf("auth.oauth2.clientSources = %q; want exactly [org platform]", got)
			}
		})
	}
}
