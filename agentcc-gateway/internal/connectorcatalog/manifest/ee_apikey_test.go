package manifest

import (
	"reflect"
	"testing"
	"testing/fstest"
)

// keyProvider is an api_key vendor MCP provider at a fixed URL, with one
// secret bearer part.
func keyProvider(app, url, extra string) string {
	return `# Fixture for the manifest validator tests, not catalog data.
schema: "connector-manifest/v1#provider"
app: ` + app + `
id: key
version: 1.0.0
kind: vendor_mcp
publisher: vendor
vendorStatus: { label: ga, source: https://example.com/mcp }
transport: { kind: http, url: ` + url + ` }
hosted: true
trusted: false
accountModes: [agent]
auth:
  kind: api_key
  credentialParts:
    - in: header
      name: Authorization
      prefix: "Bearer "
      secret: true
      label: Service account key
      help: A key your admin creates.
      helpUrl: https://example.com/keys
` + extra + `tools: { source: upstream_mcp, defaultPosture: ask }
pricing: { model: vendor_plan }
quality: { tier: listed }
lifecycle: { status: active }
x-omega: { oss: exclude }
sources:
  - fact: transport.url
    url: https://example.com/mcp
    fetchedAt: 2026-10-19
`
}

func withEEKey(t *testing.T, fsys fstest.MapFS, app, url string) {
	t.Helper()
	put(fsys, "apps/"+app+"/providers/key.yaml", keyProvider(app, url, ""))
}

func TestEEAppV2CarriesAPIKeys(t *testing.T) {
	t.Run("an api_key-only app gets an apiKey entry, an empty oauth and its mcpUrl", func(t *testing.T) {
		cat := mustLoad(t, fixture(t))
		got, ok := EEAppV2For(cat.App("close"))
		if !ok {
			t.Fatal("close is an API-key app with a fixed vendor MCP URL")
		}
		want := EEAppV2{
			EEApp: EEApp{ID: "close", Name: "Close", Description: "Sales CRM: leads, contacts and opportunities.",
				Category: "data", Group: "other", MCPURL: "https://mcp.close.com/mcp", EnvPrefix: "OMEGA_INTEGRATION_CLOSE"},
			APIKey: &EEAPIKey{Parts: []EEKeyPart{
				{In: "header", Name: "Close-API-Key", Secret: true, Label: "API key", HelpURL: "https://developer.close.com/mcp"},
				{In: "header", Name: "Close-Scope", Label: "Scope", Help: "The scope your Close admin granted the key."},
			}},
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("EEAppV2For(close) =\n%+v\nwant\n%+v", got, want)
		}
		if _, ok := EEAppFor(cat.App("close")); ok {
			t.Error("EEAppFor keeps projecting OAuth apps only")
		}
	})

	t.Run("a built-in app carries its key alongside its oauth", func(t *testing.T) {
		fsys := fixture(t)
		withEEKey(t, fsys, "github", "https://api.githubcopilot.com/mcp/")
		cat := mustLoad(t, fsys)
		got, ok := EEAppV2For(cat.App("github"))
		if !ok || got.APIKey == nil || got.OAuth.AuthorizeURL != "https://github.com/login/oauth/authorize" {
			t.Fatalf("github should keep its oauth and gain apiKey: %+v", got)
		}
		wantPart := EEKeyPart{In: "header", Name: "Authorization", Prefix: "Bearer ", Secret: true,
			Label: "Service account key", Help: "A key your admin creates.", HelpURL: "https://example.com/keys"}
		if len(got.APIKey.Parts) != 1 || got.APIKey.Parts[0] != wantPart {
			t.Fatalf("apiKey parts = %+v, want %+v", got.APIKey.Parts, wantPart)
		}
		v1, _ := EEAppFor(cat.App("github"))
		if !reflect.DeepEqual(got.EEApp, v1) {
			t.Errorf("the oauth half is today's projection:\n%+v\nwant\n%+v", got.EEApp, v1)
		}
	})

	t.Run("an app with an OAuth provider that is not built in keeps today's projection", func(t *testing.T) {
		fsys := fixture(t)
		cloneApp(t, fsys, "linear", "acme")
		edit(t, fsys, "apps/acme/providers/linear-mcp.yaml", "url: https://mcp.linear.app/mcp", "url: https://mcp.acme.example/mcp")
		withEEKey(t, fsys, "acme", "https://mcp.acme.example/mcp")
		cat := mustLoad(t, fsys)
		got, ok := EEAppV2For(cat.App("acme"))
		v1, _ := EEAppFor(cat.App("acme"))
		if !ok || got.APIKey != nil || !reflect.DeepEqual(got.EEApp, v1) {
			t.Fatalf("EEAppV2For(acme) = %+v, want %+v without apiKey", got, v1)
		}
	})

	t.Run("a key at a URL with a per-connection variable is left out", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, "apps/close/providers/close-mcp.yaml", "transport: { kind: http, url: https://mcp.close.com/mcp }\n",
			"transport:\n  kind: http\n  url: https://{site}.close.com/mcp\n  urlVariables:\n    site: {description: Your site., pattern: \"^[a-z]{2,20}$\", scope: org}\n")
		edit(t, fsys, "apps/close/providers/close-mcp.yaml", "lifecycle: { status: active }\n", "lifecycle: { status: active }\nx-omega: { oss: exclude }\n")
		cat := mustLoad(t, fsys)
		if got, ok := EEAppV2For(cat.App("close")); ok {
			t.Fatalf("close needs a per-connection host, got %+v", got)
		}
	})

	t.Run("a key part in a URL variable is left out", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, "apps/close/providers/close-mcp.yaml", "    - in: header\n      name: Close-Scope\n      secret: false\n",
			"    - in: url_variable\n      name: site\n      secret: false\n")
		edit(t, fsys, "apps/close/providers/close-mcp.yaml", "url: https://mcp.close.com/mcp", "url: \"https://{site}.close.com/mcp\"")
		edit(t, fsys, "apps/close/providers/close-mcp.yaml", "lifecycle: { status: active }\n", "lifecycle: { status: active }\nx-omega: { oss: exclude }\n")
		if _, ok := EEAppV2For(mustLoad(t, fsys).App("close")); ok {
			t.Fatal("a URL variable part needs a per-connection host")
		}
	})

	t.Run("an app excluded from EE has no apiKey", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, "apps/close/app.yaml", "lifecycle: { status: active }\n", "lifecycle: { status: active }\nx-omega: {ee: exclude}\n")
		if _, ok := EEAppV2For(mustLoad(t, fsys).App("close")); ok {
			t.Fatal("close is excluded from EE")
		}
	})

	t.Run("api_key apps do not count against the 64-app OAuth settings file", func(t *testing.T) {
		fsys := fixture(t)
		for i := 0; i < 70; i++ {
			id := "key-app-" + string(rune('a'+i/26)) + string(rune('a'+i%26))
			cloneApp(t, fsys, "close", id)
		}
		mustLoad(t, fsys)
	})
}

func TestEECheckRefusesABadAPIKeyPart(t *testing.T) {
	const p = "apps/close/providers/close-mcp.yaml"
	cases := []struct{ name, old, new, want string }{
		{"a help URL that is not https", "      helpUrl: https://developer.close.com/mcp\n", "      helpUrl: http://developer.close.com/mcp\n", "helpUrl"},
		{"label with spaces EE would trim", "      label: Scope\n", "      label: \"Scope \"\n", "EE: apiKey part Close-Scope: EE trims label"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fsys := fixture(t)
			edit(t, fsys, p, tc.old, tc.new)
			wantLoadError(t, fsys, tc.want)
		})
	}
	t.Run("an excluded app is not checked", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, "      label: Scope\n", "      label: \"Scope \"\n")
		edit(t, fsys, "apps/close/app.yaml", "lifecycle: { status: active }\n", "lifecycle: { status: active }\nx-omega: {ee: exclude}\n")
		mustLoad(t, fsys)
	})
}
