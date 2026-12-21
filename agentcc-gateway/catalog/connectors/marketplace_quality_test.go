package connectors

import (
	"os"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestMarketplaceTwinsConsolidatedAndAliasResolvable(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS("."))
	if err != nil {
		t.Fatalf("LoadCatalog: %v", err)
	}
	pairs := [][2]string{
		{"grafana", "grafana-mcp"},
		{"axiom", "axiom-mcp"},
		{"clickhouse", "clickhouse-mcp"},
		{"digitalocean", "digitalocean-mcp"},
		{"github", "github-remote-mcp"},
		{"gitlab", "gitlab-remote-mcp"},
		{"incident-io", "incident-io-mcp"},
	}
	for _, pair := range pairs {
		canonID, twinID := pair[0], pair[1]
		twin := cat.App(twinID)
		if twin == nil {
			t.Fatalf("expected sunset alias record %s to remain present", twinID)
		}
		if twin.Lifecycle.Status != "sunset" || twin.Lifecycle.ReplacedBy != canonID {
			t.Fatalf("%s lifecycle = %+v, want status=sunset replacedBy=%s", twinID, twin.Lifecycle, canonID)
		}
		resolved, chain := manifest.ResolveAppAlias(cat, twinID)
		if resolved == nil || resolved.ID != canonID {
			t.Fatalf("ResolveAppAlias(%s) = %+v, want %s", twinID, resolved, canonID)
		}
		if len(chain) != 1 || chain[0] != twinID {
			t.Fatalf("ResolveAppAlias(%s) chain = %v, want [%s]", twinID, chain, twinID)
		}
		if resolved.Provider("vendor-mcp") == nil {
			t.Fatalf("canonical app %s missing consolidated vendor-mcp provider", canonID)
		}
	}
}

func TestPopularConnectorOperationsAndTriggersPresent(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS("."))
	if err != nil {
		t.Fatalf("LoadCatalog: %v", err)
	}

	gmail := cat.App("gmail")
	if gmail == nil {
		t.Fatal("gmail app missing")
	}
	gmailRest := gmail.Provider("futureagi-rest")
	if gmailRest == nil {
		t.Fatal("gmail/futureagi-rest provider missing")
	}
	gmailTools := map[string]bool{}
	for _, tool := range gmailRest.AllTools() {
		gmailTools[tool.Name] = true
	}
	for _, want := range []string{"list_filters", "create_filter", "delete_filter"} {
		if !gmailTools[want] {
			t.Errorf("gmail/futureagi-rest missing expected operation %q", want)
		}
	}
	if !slices.Contains(gmailRest.Auth.OAuth2.Scopes, "https://www.googleapis.com/auth/gmail.settings.basic") {
		t.Error("gmail/futureagi-rest missing gmail.settings.basic OAuth scope")
	}
	if gmailRest.Triggers == nil || len(gmailRest.Triggers.Events) == 0 || gmailRest.Triggers.Events[0].Event != "new_email" {
		t.Errorf("gmail/futureagi-rest missing new_email trigger: %+v", gmailRest.Triggers)
	}

	twilio := cat.App("twilio")
	if twilio == nil {
		t.Fatal("twilio app missing")
	}
	if twilio.Lifecycle.Status != "active" {
		t.Errorf("twilio lifecycle status = %q, want active", twilio.Lifecycle.Status)
	}
	twilioRest := twilio.Provider("futureagi-rest")
	if twilioRest == nil {
		t.Fatal("twilio/futureagi-rest provider missing")
	}
	twilioTools := map[string]bool{}
	for _, tool := range twilioRest.AllTools() {
		twilioTools[tool.Name] = true
	}
	for _, want := range []string{"list_recordings", "get_recording", "get_recording_media"} {
		if !twilioTools[want] {
			t.Errorf("twilio/futureagi-rest missing expected operation %q", want)
		}
	}

	jira := cat.App("jira")
	if jira == nil {
		t.Fatal("jira app missing")
	}
	jiraRest := jira.Provider("futureagi-rest")
	if jiraRest == nil {
		t.Fatal("jira/futureagi-rest provider missing")
	}
	if jiraRest.Triggers == nil || len(jiraRest.Triggers.Events) == 0 || jiraRest.Triggers.Events[0].Event != "issue_created" {
		t.Errorf("jira/futureagi-rest missing issue_created trigger: %+v", jiraRest.Triggers)
	}
}
