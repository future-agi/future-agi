package emit

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle/canonjson"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// keyProvider is a fixed-URL vendor MCP provider with one secret bearer part.
func keyProvider(app, url string) *manifest.Provider {
	p := oauthProvider(app, "key", manifest.KindVendorMCP, url)
	p.Auth = manifest.Auth{Kind: manifest.AuthAPIKey, CredentialParts: []manifest.CredentialPart{
		{In: "header", Name: "Authorization", Prefix: "Bearer ", Secret: true, Label: "Service account key",
			Help: "A key your admin creates.", HelpURL: "https://" + app + ".example.com/keys"},
	}}
	return p
}

func apiKeyCatalog() *manifest.Catalog {
	return &manifest.Catalog{Apps: []*manifest.App{
		appWith("atlassian", oauthProvider("atlassian", "rovo-mcp", manifest.KindVendorMCP, "https://mcp.atlassian.example.com/v2/mcp"),
			keyProvider("atlassian", "https://mcp.atlassian.example.com/v2/mcp")),
		appWith("acme", oauthProvider("acme", "mcp", manifest.KindVendorMCP, "https://mcp.acme.example.com/mcp")),
		appWith("keyonly", keyProvider("keyonly", "https://mcp.keyonly.example.com/mcp")),
	}}
}

func TestEEAppsV2CarriesAPIKeys(t *testing.T) {
	cat := apiKeyCatalog()
	files := emitTarget(t, TargetEEApps, cat, testMeta)

	// The v1 files are what today's EE reads: no apiKey, only OAuth apps.
	v1 := list(t, parse(t, files["ee-apps.json"]), "apps")
	var v1ids []string
	for _, app := range v1 {
		v1ids = append(v1ids, member(app, "id").(string))
		if _, has := app.Get("apiKey"); has {
			t.Errorf("ee-apps.json app %v carries apiKey", member(app, "id"))
		}
	}
	if want := []string{"atlassian", "acme"}; !slices.Equal(v1ids, want) {
		t.Fatalf("ee-apps.json apps %v, want %v", v1ids, want)
	}
	if s := member(parse(t, files["ee-apps.json"]), "schema"); s != EEAppsSchema {
		t.Errorf("ee-apps.json schema %v, want %s", s, EEAppsSchema)
	}

	data, ok := files["ee-apps-v2.json"]
	if !ok {
		t.Fatalf("no ee-apps-v2.json among %v", files.Paths())
	}
	doc := parse(t, data)
	if s := member(doc, "schema"); s != EEAppsV2Schema || EEAppsV2Schema != "connector-ee-apps/v2" {
		t.Errorf("ee-apps-v2.json schema %v, want connector-ee-apps/v2", s)
	}
	byID := map[string]canonjson.Object{}
	for _, app := range list(t, doc, "apps") {
		byID[member(app, "id").(string)] = app
	}
	if len(byID) != 3 {
		t.Fatalf("v2 apps %v, want acme, atlassian and keyonly", byID)
	}
	// atlassian: the oauth it has today, and the key beside it.
	at := byID["atlassian"]
	if member(member(at, "oauth").(canonjson.Object), "authorizeUrl") != "https://auth.atlassian.example.com/authorize" {
		t.Errorf("atlassian lost its oauth: %v", at)
	}
	key, _ := at.Get("apiKey")
	parts := list(t, key.(canonjson.Object), "parts")
	if len(parts) != 1 || member(parts[0], "name") != "Authorization" || member(parts[0], "prefix") != "Bearer " ||
		member(parts[0], "secret") != true || member(parts[0], "label") != "Service account key" ||
		member(parts[0], "in") != "header" || member(parts[0], "helpUrl") != "https://atlassian.example.com/keys" {
		t.Errorf("atlassian apiKey parts: %v", parts)
	}
	// A key-only app: an apiKey entry, an empty oauth and its mcpUrl.
	ko := byID["keyonly"]
	if oauth := member(ko, "oauth").(canonjson.Object); len(oauth) != 0 {
		t.Errorf("keyonly oauth %v, want empty", oauth)
	}
	if member(ko, "mcpUrl") != "https://mcp.keyonly.example.com/mcp" {
		t.Errorf("keyonly mcpUrl %v", member(ko, "mcpUrl"))
	}
	if _, has := ko.Get("apiKey"); !has {
		t.Error("keyonly has no apiKey")
	}
	// An OAuth app that is not built in is exactly its v1 definition.
	if _, has := byID["acme"].Get("apiKey"); has {
		t.Error("acme gained an apiKey")
	}
}

func TestEEAppsV2RefusesWhatEEWouldRefuse(t *testing.T) {
	cat := apiKeyCatalog()
	cat.Apps[2].Providers[0].Auth.CredentialParts[0].Name = "Bad Name"
	_, err := Target(TargetEEApps, cat, testMeta)
	wantError(t, err, "not an HTTP header name")

	cat = apiKeyCatalog()
	cat.Apps[2].Providers[0].Auth.CredentialParts[0].Value = "default-secret"
	_, err = Target(TargetEEApps, cat, testMeta)
	wantError(t, err, "secret")
}

func TestCheckEEAppsV2File(t *testing.T) {
	cat := apiKeyCatalog()
	data := emitTarget(t, TargetEEApps, cat, testMeta)["ee-apps-v2.json"]
	if err := CheckEEAppsV2File(data); err != nil {
		t.Fatalf("the emitted file: %v", err)
	}
	if err := CheckEEAppsV2File([]byte(`{"apps": [{"id": "x"}]}`)); err == nil {
		t.Error("a malformed file passed")
	}
}
