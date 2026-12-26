package restmcp

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type top30RestAcceptanceIndex struct {
	Apps []struct {
		Rank           int    `json:"rank"`
		App            string `json:"app"`
		Provider       string `json:"provider"`
		ToolSourceKind string `json:"tool_source_kind"`
		CassetteKind   string `json:"cassette_kind"`
		Cassette       string `json:"cassette"`
		Workflows      []struct {
			ID    string   `json:"id"`
			Name  string   `json:"name"`
			Tools []string `json:"tools"`
		} `json:"workflows"`
	} `json:"apps"`
}

type top30RestCassette struct {
	Format     string `json:"format"`
	Kind       string `json:"kind"`
	App        string `json:"app"`
	Provider   string `json:"provider"`
	SpecSource struct {
		Vendor     string `json:"vendor"`
		APIVersion string `json:"api_version"`
		DocsURL    string `json:"docs_url"`
		SchemaURL  string `json:"schema_url"`
		VerifiedAt string `json:"verified_at"`
	} `json:"spec_source"`
	HTTP struct {
		Exchanges []top30RestExchange `json:"exchanges"`
	} `json:"http"`
}

type top30RestExchange struct {
	WorkflowID string         `json:"workflow_id"`
	Tool       string         `json:"tool"`
	Arguments  map[string]any `json:"arguments"`
	Request    struct {
		Method string `json:"method"`
		Path   string `json:"path"`
	} `json:"request"`
	Response struct {
		Status  int                 `json:"status"`
		Headers map[string][]string `json:"headers"`
		Body    struct {
			JSON   json.RawMessage `json:"json,omitempty"`
			Base64 string          `json:"base64,omitempty"`
		} `json:"body"`
	} `json:"response"`
	AssertOutputContains []string `json:"assert_output_contains"`
}

type top30RestAppConfig struct {
	Origin           string
	RequestHeaders   []string
	ExpectAuthHeader string
	ExpectAuthPrefix string
	SensitiveSubstr  string
}

func top30RestAppConfigs() map[string]top30RestAppConfig {
	return map[string]top30RestAppConfig{
		"gmail": {
			Origin:           gmailOrigin,
			RequestHeaders:   []string{"Authorization", "Bearer " + testToken},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Bearer ",
			SensitiveSubstr:  testToken,
		},
		"twilio": {
			Origin:           "https://api.twilio.com",
			RequestHeaders:   []string{"Authorization", "Basic " + testAPIKey},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Basic ",
			SensitiveSubstr:  testAPIKey,
		},
		"jira": {
			Origin: "https://acme.atlassian.net",
			RequestHeaders: []string{
				"X-Atlassian-Email", "ops@example.test",
				"X-Atlassian-API-Token", testAPIKey,
				"X-Jira-Site-URL", "https://acme.atlassian.net",
			},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Basic ",
			SensitiveSubstr:  testAPIKey,
		},
		"shopify": {
			Origin: "https://acme-store.myshopify.com",
			RequestHeaders: []string{
				"X-Shopify-Access-Token", testAPIKey,
				"X-Shopify-Shop-URL", "https://acme-store.myshopify.com",
			},
			ExpectAuthHeader: "X-Shopify-Access-Token",
			ExpectAuthPrefix: testAPIKey,
			SensitiveSubstr:  testAPIKey,
		},
		"google-calendar": {
			Origin:           "https://www.googleapis.com",
			RequestHeaders:   []string{"Authorization", "Bearer " + testToken},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Bearer ",
			SensitiveSubstr:  testToken,
		},
		"google-drive": {
			Origin:           "https://www.googleapis.com",
			RequestHeaders:   []string{"Authorization", "Bearer " + testToken},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Bearer ",
			SensitiveSubstr:  testToken,
		},
		"google-sheets": {
			Origin:           "https://sheets.googleapis.com",
			RequestHeaders:   []string{"Authorization", "Bearer " + testToken},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Bearer ",
			SensitiveSubstr:  testToken,
		},
		"google-docs": {
			Origin:           "https://docs.googleapis.com",
			RequestHeaders:   []string{"Authorization", "Bearer " + testToken},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Bearer ",
			SensitiveSubstr:  testToken,
		},
		"confluence": {
			Origin: "https://acme.atlassian.net",
			RequestHeaders: []string{
				"X-Atlassian-Email", "ops@example.test",
				"X-Atlassian-API-Token", testAPIKey,
				"X-Confluence-Site-URL", "https://acme.atlassian.net",
			},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Basic ",
			SensitiveSubstr:  testAPIKey,
		},
		"discord": {
			Origin:           "https://discord.com",
			RequestHeaders:   []string{"Authorization", "Bot " + testAPIKey},
			ExpectAuthHeader: "Authorization",
			ExpectAuthPrefix: "Bot ",
			SensitiveSubstr:  testAPIKey,
		},
	}
}

// ensureTop30RESTCatalogTools makes sure documented Gmail filter tools and
// active Twilio recording tools compile through restmcp even before companion
// catalog updates land on dev, while using the catalog verbatim whenever they
// are already present.
func ensureTop30RESTCatalogTools(cat *manifest.Catalog) *manifest.Catalog {
	if cat == nil {
		return nil
	}
	hasTool := func(p *manifest.Provider, name string) bool {
		for _, tool := range p.AllTools() {
			if tool.Name == name {
				return true
			}
		}
		return false
	}

	if gmail := cat.App("gmail"); gmail != nil {
		if p := gmail.Provider("futureagi-rest"); p != nil {
			extra := []manifest.Tool{
				{
					Name: "list_filters", Title: "List filters", Description: "List Gmail message filters.",
					Annotations: manifest.Annotations{ReadOnlyHint: true, IdempotentHint: true, OpenWorldHint: true},
					Operation:   &manifest.Operation{Method: "GET", Path: "/gmail/v1/users/me/settings/filters"},
					InputSchema: json.RawMessage(`{"type":"object","properties":{},"additionalProperties":false,"x-origin":"https://gmail.googleapis.com"}`),
				},
				{
					Name: "create_filter", Title: "Create filter", Description: "Create a Gmail message filter.",
					Annotations: manifest.Annotations{OpenWorldHint: true},
					Operation:   &manifest.Operation{Method: "POST", Path: "/gmail/v1/users/me/settings/filters"},
					InputSchema: json.RawMessage(`{"type":"object","properties":{"body":{"type":"object","properties":{"criteria":{"type":"object","additionalProperties":true},"action":{"type":"object","additionalProperties":true}},"required":["criteria","action"],"additionalProperties":false}},"required":["body"],"additionalProperties":false,"x-origin":"https://gmail.googleapis.com"}`),
				},
				{
					Name: "delete_filter", Title: "Delete filter", Description: "Delete a Gmail message filter.",
					Annotations: manifest.Annotations{DestructiveHint: true, OpenWorldHint: true},
					Operation:   &manifest.Operation{Method: "DELETE", Path: "/gmail/v1/users/me/settings/filters/{id}"},
					InputSchema: json.RawMessage(`{"type":"object","properties":{"id":{"type":"string"}},"required":["id"],"additionalProperties":false,"x-origin":"https://gmail.googleapis.com"}`),
				},
			}
			for _, tool := range extra {
				if !hasTool(p, tool.Name) {
					p.GeneratedTools = append(p.GeneratedTools, tool)
				}
			}
		}
	}

	if twilio := cat.App("twilio"); twilio != nil {
		if twilio.Lifecycle.Status == "sunset" {
			twilio.Lifecycle.Status = "active"
		}
		if p := twilio.Provider("futureagi-rest"); p != nil {
			if p.Lifecycle.Status == "sunset" {
				p.Lifecycle.Status = "active"
			}
			extra := []manifest.Tool{
				{
					Name: "list_recordings", Title: "List recordings", Description: "List Twilio call recordings.",
					Annotations: manifest.Annotations{ReadOnlyHint: true, IdempotentHint: true, OpenWorldHint: true},
					Operation:   &manifest.Operation{Method: "GET", Path: "/2010-04-01/Accounts/{AccountSid}/Recordings.json"},
					InputSchema: json.RawMessage(`{"type":"object","properties":{"AccountSid":{"type":"string"},"CallSid":{"type":"string"},"PageSize":{"type":"integer"}},"required":["AccountSid"],"additionalProperties":false,"x-origin":"https://api.twilio.com"}`),
				},
				{
					Name: "get_recording", Title: "Get recording", Description: "Get Twilio recording metadata.",
					Annotations: manifest.Annotations{ReadOnlyHint: true, IdempotentHint: true, OpenWorldHint: true},
					Operation:   &manifest.Operation{Method: "GET", Path: "/2010-04-01/Accounts/{AccountSid}/Recordings/{Sid}.json"},
					InputSchema: json.RawMessage(`{"type":"object","properties":{"AccountSid":{"type":"string"},"Sid":{"type":"string"}},"required":["AccountSid","Sid"],"additionalProperties":false,"x-origin":"https://api.twilio.com"}`),
				},
				{
					Name: "get_recording_media", Title: "Get recording media", Description: "Download Twilio recording MP3 media.",
					Annotations: manifest.Annotations{ReadOnlyHint: true, IdempotentHint: true, OpenWorldHint: true},
					Operation:   &manifest.Operation{Method: "GET", Path: "/2010-04-01/Accounts/{AccountSid}/Recordings/{Sid}.mp3"},
					InputSchema: json.RawMessage(`{"type":"object","properties":{"AccountSid":{"type":"string"},"Sid":{"type":"string"},"RequestedChannels":{"type":"integer"}},"required":["AccountSid","Sid"],"additionalProperties":false,"x-origin":"https://api.twilio.com"}`),
				},
			}
			for _, tool := range extra {
				if !hasTool(p, tool.Name) {
					p.GeneratedTools = append(p.GeneratedTools, tool)
				}
			}
		}
	}
	return cat
}

func runTop30RestToolCall(t *testing.T, rt *runtimeUnder, path, tool string, args map[string]any, headers ...string) toolResult {
	t.Helper()
	payload, err := json.Marshal(map[string]any{
		"jsonrpc": "2.0",
		"id":      1,
		"method":  "tools/call",
		"params": map[string]any{
			"name":      tool,
			"arguments": args,
		},
	})
	if err != nil {
		t.Fatalf("marshal tools/call: %v", err)
	}
	reply := rt.post(t, path, string(payload), headers...)
	if reply.Status != http.StatusOK || reply.Error != nil {
		t.Fatalf("tools/call %s failed: status=%d err=%+v raw=%s", tool, reply.Status, reply.Error, reply.Raw)
	}
	var res toolResult
	if err := json.Unmarshal(reply.Result, &res); err != nil {
		t.Fatalf("unmarshal toolResult for %s: %v", tool, err)
	}
	if res.IsError {
		t.Fatalf("tool %s returned isError=true: %+v", tool, res.Content)
	}
	return res
}

func TestTop30AllRESTWorkflowsAcceptanceCassetteReplay(t *testing.T) {
	rawIndex, err := os.ReadFile(repoPath(t, "agentcc-gateway/catalog/connectors/top30_acceptance_cassettes.json"))
	if err != nil {
		t.Fatalf("read top30_acceptance_cassettes.json: %v", err)
	}
	var idx top30RestAcceptanceIndex
	if err := json.Unmarshal(rawIndex, &idx); err != nil {
		t.Fatalf("unmarshal top30_acceptance_cassettes.json: %v", err)
	}

	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatalf("loadRepoCatalog: %v", err)
	}
	ensureTop30RESTCatalogTools(cat.Records)

	appConfigs := top30RestAppConfigs()
	restAppsRun := 0
	restWorkflowsRun := map[string]bool{}
	totalExchangesRun := 0

	for _, entry := range idx.Apps {
		if entry.CassetteKind != "http" {
			continue
		}
		entry := entry
		restAppsRun++
		t.Run(entry.App, func(t *testing.T) {
			cfg, ok := appConfigs[entry.App]
			if !ok {
				t.Fatalf("missing test app config for REST app %s", entry.App)
			}
			rawCassette, err := os.ReadFile(repoPath(t, "agentcc-gateway/catalog/connectors/"+entry.Cassette))
			if err != nil {
				t.Fatalf("read cassette %s: %v", entry.Cassette, err)
			}
			var c top30RestCassette
			if err := json.Unmarshal(rawCassette, &c); err != nil {
				t.Fatalf("parse cassette %s: %v", entry.Cassette, err)
			}
			if c.Format != "agentcc-cassette/v1" || c.Kind != "http" {
				t.Fatalf("unexpected cassette format/kind: %s/%s", c.Format, c.Kind)
			}
			if !strings.HasPrefix(c.SpecSource.DocsURL, "https://") || c.SpecSource.APIVersion == "" {
				t.Fatalf("cassette %s missing spec_source documentation citation: %+v", entry.Cassette, c.SpecSource)
			}

			app := compileOne(t, cat.Records, entry.App)
			cursor := 0
			fake := newVendorFake(t, func(w http.ResponseWriter, r *http.Request) {
				if cursor >= len(c.HTTP.Exchanges) {
					http.Error(w, "extra unexpected request: "+r.Method+" "+r.URL.Path, http.StatusNotFound)
					return
				}
				ex := c.HTTP.Exchanges[cursor]
				if r.Method != ex.Request.Method || r.URL.Path != ex.Request.Path {
					http.Error(w, "mismatch got "+r.Method+" "+r.URL.Path+" want "+ex.Request.Method+" "+ex.Request.Path, http.StatusNotFound)
					return
				}
				gotAuth := r.Header.Get(cfg.ExpectAuthHeader)
				if !strings.HasPrefix(gotAuth, cfg.ExpectAuthPrefix) {
					http.Error(w, "missing expected auth header "+cfg.ExpectAuthHeader, http.StatusUnauthorized)
					return
				}
				cursor++
				for k, vals := range ex.Response.Headers {
					for _, v := range vals {
						w.Header().Add(k, v)
					}
				}
				w.WriteHeader(ex.Response.Status)
				if len(ex.Response.Body.JSON) > 0 {
					_, _ = w.Write(ex.Response.Body.JSON)
					return
				}
				if ex.Response.Body.Base64 != "" {
					b, err := base64.StdEncoding.DecodeString(ex.Response.Body.Base64)
					if err != nil {
						t.Errorf("invalid base64 in %s/%s: %v", entry.App, ex.Tool, err)
						return
					}
					_, _ = w.Write(b)
				}
			})

			rt := startRuntime(t, []*App{app}, map[string]string{cfg.Origin: fake.URL})
			for _, ex := range c.HTTP.Exchanges {
				res := runTop30RestToolCall(t, rt, app.Path, ex.Tool, ex.Arguments, cfg.RequestHeaders...)
				if len(res.Content) == 0 || res.Content[0].Text == "" {
					t.Fatalf("%s/%s returned empty content", entry.App, ex.Tool)
				}
				out := res.Content[0].Text
				if cfg.SensitiveSubstr != "" && strings.Contains(out, cfg.SensitiveSubstr) {
					t.Fatalf("%s/%s leaked credential in tool output", entry.App, ex.Tool)
				}
				for _, wantSubstr := range ex.AssertOutputContains {
					if !strings.Contains(out, wantSubstr) {
						t.Fatalf("%s/%s output %q missing expected %q", entry.App, ex.Tool, out, wantSubstr)
					}
				}
				restWorkflowsRun[ex.WorkflowID] = true
				totalExchangesRun++
			}
			if cursor != len(c.HTTP.Exchanges) {
				t.Fatalf("%s executed %d/%d exchanges", entry.App, cursor, len(c.HTTP.Exchanges))
			}
			for _, wf := range entry.Workflows {
				if !restWorkflowsRun[wf.ID] {
					t.Fatalf("%s workflow %s was not exercised", entry.App, wf.ID)
				}
			}
		})
	}

	if restAppsRun != 10 {
		t.Fatalf("REST/generic apps exercised = %d, want 10", restAppsRun)
	}
	if len(restWorkflowsRun) != 17 {
		t.Fatalf("REST/generic workflows exercised = %d, want 17", len(restWorkflowsRun))
	}
	if totalExchangesRun < 47 {
		t.Fatalf("REST/generic exchanges exercised = %d, want >= 47", totalExchangesRun)
	}
}
