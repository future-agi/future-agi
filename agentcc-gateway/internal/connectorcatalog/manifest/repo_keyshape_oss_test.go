package manifest_test

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/emit"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func loadKeyshapeRepoCatalog(t *testing.T) *manifest.Catalog {
	t.Helper()
	root := filepath.Join("..", "..", "..", "catalog", "connectors")
	cat, err := manifest.LoadDir(os.DirFS(root))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid: %v", err)
	}
	if err := manifest.CheckL1(cat); err != nil {
		t.Fatal(err)
	}
	if err := manifest.CheckPublic(cat); err != nil {
		t.Fatal(err)
	}
	return cat
}

// These fourteen records need one secret header, not necessarily a Bearer
// token. Relisting them must preserve the declared case, prefix and placement
// in the catalog, where Omega reads credentialParts. The emitted registry must
// keep its existing schema, without authHeader or authPrefix members. This
// external test package avoids a manifest -> emit import cycle.
func TestRepoCatalogListsSingleHeaderKeysInOSS(t *testing.T) {
	cat := loadKeyshapeRepoCatalog(t)
	files, err := emit.Target(emit.TargetOSSRegistry, cat, emit.Meta{
		Version: "2026.11.16.0", SHA256: strings.Repeat("ab", 32),
	})
	if err != nil {
		t.Fatal(err)
	}
	type server struct {
		ID         string          `json:"id"`
		Auth       string          `json:"auth"`
		URL        string          `json:"url"`
		AuthHeader json.RawMessage `json:"authHeader"`
		AuthPrefix json.RawMessage `json:"authPrefix"`
	}
	var registry struct {
		Servers []server `json:"servers"`
	}
	if err := json.Unmarshal(files["oss-registry.json"], &registry); err != nil {
		t.Fatal(err)
	}
	byID := make(map[string]server, len(registry.Servers))
	for _, s := range registry.Servers {
		// RawMessage detects present keys even when their value is null.
		if s.AuthHeader != nil || s.AuthPrefix != nil {
			t.Errorf("server %s: oss-registry.json must omit authHeader and authPrefix; shapes belong in catalog credentialParts", s.ID)
		}
		if _, duplicate := byID[s.ID]; duplicate {
			t.Fatalf("duplicate emitted OSS id %s", s.ID)
		}
		byID[s.ID] = s
	}
	for _, c := range []struct{ app, provider, header, prefix string }{
		{"fal-ai", "api-key", "Authorization", "Key "},
		{"google-maps", "grounding-lite", "X-Goog-Api-Key", ""},
		{"anchor-browser", "api-key", "anchor-api-key", ""},
		{"cloudinary", "api-key", "cloudinary-url", ""},
		{"mux", "api-key", "Authorization", "Basic "},
		{"semrush", "api-key", "Authorization", "Apikey "},
		{"statsig", "api-key", "statsig-api-key", ""},
		{"stigg", "api-key", "X-API-KEY", ""},
		{"apollo", "api-key", "X-Api-Key", ""},
		{"bitbucket", "api-key", "Authorization", "Basic "},
		{"exa", "api-key", "x-api-key", ""},
		{"gitlab", "pat", "PRIVATE-TOKEN", ""},
		{"logz-io", "api-key", "X-API-TOKEN", ""},
		{"se-ranking", "api-key", "X-Api-Key", ""},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			a := cat.App(c.app)
			if a == nil || a.Provider(c.provider) == nil {
				t.Fatal("missing app or provider")
			}
			p := a.Provider(c.provider)
			if a.XOmega != nil && a.XOmega.OSS == "exclude" {
				t.Error("app is excluded from OSS")
			}
			if p.XOmega != nil && (p.XOmega.OSS == "exclude" || p.XOmega.OSSID != "") {
				t.Error("provider must be included without an unnecessary OSS id override")
			}
			if p.Version != "1.1.0" {
				t.Errorf("version %s; relisting requires the minor bump to 1.1.0", p.Version)
			}
			if p.Auth.Kind != manifest.AuthAPIKey || len(p.Auth.CredentialParts) != 1 {
				t.Fatal("want exactly one API-key credential part")
			}
			part := p.Auth.CredentialParts[0]
			if part.In != "header" || part.Name != c.header || part.Prefix != c.prefix || !part.Secret || part.Value != "" {
				t.Errorf("credential part must stay a secret header %s with prefix %q and no stored value", c.header, c.prefix)
			}
			listed := false
			for _, s := range manifest.OSSListed(a) {
				if s.Provider == p {
					listed = true
					if s.ID != c.app {
						t.Errorf("OSS id %s; want %s", s.ID, c.app)
					}
				}
			}
			if !listed {
				t.Error("provider is not OSS-listed")
			}
			s, ok := byID[c.app]
			if !ok {
				t.Fatal("provider is absent from oss-registry.json")
			}
			if s.Auth != "api_key" || s.URL != p.Transport.URL {
				t.Error("emitted auth kind or URL differs from the provider")
			}
		})
	}
}

func TestRepoCatalogKeepsMultipartAndQueryKeysExcluded(t *testing.T) {
	cat := loadKeyshapeRepoCatalog(t)
	for _, id := range []string{"splunk", "axiom", "close", "plane", "browserbase", "tavily"} {
		t.Run(id, func(t *testing.T) {
			a := cat.App(id)
			if a == nil || a.Provider("api-key") == nil {
				t.Fatal("missing app or API-key provider")
			}
			p := a.Provider("api-key")
			if p.XOmega == nil || p.XOmega.OSS != "exclude" {
				t.Error("multipart and query-key records are outside the single-header relist")
			}
			for _, s := range manifest.OSSListed(a) {
				if s.Provider == p {
					t.Errorf("unexpected OSS listing %s", s.ID)
				}
			}
		})
	}
}
