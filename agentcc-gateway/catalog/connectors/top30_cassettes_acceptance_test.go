package connectors

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type top30AcceptanceIndex struct {
	Schema        string                    `json:"schema"`
	Version       string                    `json:"version"`
	UpdatedAt     string                    `json:"updated_at"`
	AppCount      int                       `json:"app_count"`
	WorkflowCount int                       `json:"workflow_count"`
	Apps          []top30AcceptanceAppEntry `json:"apps"`
}

type top30AcceptanceAppEntry struct {
	Rank           int                       `json:"rank"`
	App            string                    `json:"app"`
	Provider       string                    `json:"provider"`
	ToolSourceKind string                    `json:"tool_source_kind"`
	CassetteKind   string                    `json:"cassette_kind"`
	Cassette       string                    `json:"cassette"`
	SpecSource     top30CassetteSpecSource   `json:"spec_source"`
	Workflows      []top30AcceptanceWorkflow `json:"workflows"`
}

type top30CassetteSpecSource struct {
	Vendor      string `json:"vendor"`
	APIVersion  string `json:"api_version"`
	DocsURL     string `json:"docs_url"`
	SchemaURL   string `json:"schema_url"`
	CaptureMode string `json:"capture_mode"`
	VerifiedAt  string `json:"verified_at"`
}

type top30AcceptanceWorkflow struct {
	ID    string   `json:"id"`
	Name  string   `json:"name"`
	Tools []string `json:"tools"`
}

type top30CassetteDocument struct {
	Format         string                    `json:"format"`
	Kind           string                    `json:"kind"`
	App            string                    `json:"app"`
	Provider       string                    `json:"provider"`
	ToolSourceKind string                    `json:"tool_source_kind"`
	RecordedAt     string                    `json:"recorded_at"`
	Notice         string                    `json:"notice"`
	SpecSource     top30CassetteSpecSource   `json:"spec_source"`
	Workflows      []top30AcceptanceWorkflow `json:"workflows"`
	HTTP           *struct {
		Exchanges []struct {
			WorkflowID string `json:"workflow_id"`
			Tool       string `json:"tool"`
			Request    struct {
				Method string `json:"method"`
				Path   string `json:"path"`
			} `json:"request"`
			Response struct {
				Status int `json:"status"`
			} `json:"response"`
			AssertOutputContains []string `json:"assert_output_contains"`
		} `json:"exchanges"`
	} `json:"http,omitempty"`
	MCP *struct {
		ProtocolVersion string `json:"protocol_version"`
		Tools           []struct {
			Name string `json:"name"`
		} `json:"tools"`
		Calls []struct {
			WorkflowID           string   `json:"workflow_id"`
			Tool                 string   `json:"tool"`
			AssertOutputContains []string `json:"assert_output_contains"`
		} `json:"calls"`
	} `json:"mcp,omitempty"`
}

func TestTop30AcceptanceCassettesCompleteAndSpecSourced(t *testing.T) {
	raw, err := os.ReadFile("top30_acceptance_cassettes.json")
	if err != nil {
		t.Fatalf("read top30_acceptance_cassettes.json: %v", err)
	}
	var idx top30AcceptanceIndex
	if err := json.Unmarshal(raw, &idx); err != nil {
		t.Fatalf("unmarshal top30_acceptance_cassettes.json: %v", err)
	}
	if idx.Schema != "connector-top30-acceptance-cassettes/v1" {
		t.Fatalf("schema = %q, want connector-top30-acceptance-cassettes/v1", idx.Schema)
	}
	if idx.AppCount != 30 || len(idx.Apps) != 30 {
		t.Fatalf("apps = %d (app_count=%d), want 30", len(idx.Apps), idx.AppCount)
	}
	if idx.WorkflowCount != 37 {
		t.Fatalf("workflow_count = %d, want 37", idx.WorkflowCount)
	}

	cat, err := manifest.LoadDir(os.DirFS("."))
	if err != nil {
		t.Fatalf("manifest.LoadDir: %v", err)
	}

	seenApps := map[string]bool{}
	seenWorkflows := map[string]bool{}
	totalWorkflows := 0

	for i, entry := range idx.Apps {
		if entry.Rank != i+1 {
			t.Errorf("app %s rank = %d, want %d", entry.App, entry.Rank, i+1)
		}
		if seenApps[entry.App] {
			t.Errorf("duplicate app %s", entry.App)
		}
		seenApps[entry.App] = true

		app := cat.App(entry.App)
		if app == nil {
			t.Fatalf("app %q not found in catalog", entry.App)
		}
		prov := app.Provider(entry.Provider)
		if prov == nil {
			t.Fatalf("app %q missing provider %q", entry.App, entry.Provider)
		}

		cBytes, err := os.ReadFile(filepath.Clean(entry.Cassette))
		if err != nil {
			t.Fatalf("app %s cassette %s unreadable: %v", entry.App, entry.Cassette, err)
		}
		var doc top30CassetteDocument
		if err := json.Unmarshal(cBytes, &doc); err != nil {
			t.Fatalf("app %s cassette %s invalid JSON: %v", entry.App, entry.Cassette, err)
		}
		if doc.Format != "agentcc-cassette/v1" {
			t.Errorf("app %s cassette format = %q, want agentcc-cassette/v1", entry.App, doc.Format)
		}
		if doc.App != entry.App || doc.Provider != entry.Provider || doc.Kind != entry.CassetteKind {
			t.Errorf("app %s cassette header mismatch: got (%s,%s,%s)", entry.App, doc.App, doc.Provider, doc.Kind)
		}
		if doc.SpecSource.Vendor == "" || doc.SpecSource.APIVersion == "" ||
			!strings.HasPrefix(doc.SpecSource.DocsURL, "https://") ||
			!strings.HasPrefix(doc.SpecSource.SchemaURL, "https://") ||
			doc.SpecSource.VerifiedAt == "" {
			t.Errorf("app %s cassette missing required spec_source metadata: %+v", entry.App, doc.SpecSource)
		}

		wfCovered := map[string]int{}
		switch doc.Kind {
		case "http":
			if doc.HTTP == nil || len(doc.HTTP.Exchanges) == 0 {
				t.Fatalf("app %s http cassette has no exchanges", entry.App)
			}
			for _, ex := range doc.HTTP.Exchanges {
				if ex.WorkflowID == "" || ex.Tool == "" || ex.Request.Method == "" || ex.Request.Path == "" || ex.Response.Status == 0 {
					t.Errorf("app %s incomplete http exchange: %+v", entry.App, ex)
				}
				if len(ex.AssertOutputContains) == 0 {
					t.Errorf("app %s exchange %s missing assert_output_contains", entry.App, ex.Tool)
				}
				wfCovered[ex.WorkflowID]++
			}
		case "mcp":
			if doc.MCP == nil || len(doc.MCP.Tools) == 0 || len(doc.MCP.Calls) == 0 {
				t.Fatalf("app %s mcp cassette missing tools or calls", entry.App)
			}
			declaredTools := map[string]bool{}
			for _, tool := range doc.MCP.Tools {
				declaredTools[tool.Name] = true
			}
			for _, call := range doc.MCP.Calls {
				if !declaredTools[call.Tool] {
					t.Errorf("app %s mcp call %s not declared in mcp.tools", entry.App, call.Tool)
				}
				if len(call.AssertOutputContains) == 0 {
					t.Errorf("app %s mcp call %s missing assert_output_contains", entry.App, call.Tool)
				}
				wfCovered[call.WorkflowID]++
			}
		default:
			t.Errorf("app %s unsupported cassette kind %q", entry.App, doc.Kind)
		}

		for _, wf := range entry.Workflows {
			totalWorkflows++
			if seenWorkflows[wf.ID] {
				t.Errorf("duplicate workflow id %q", wf.ID)
			}
			seenWorkflows[wf.ID] = true
			if wfCovered[wf.ID] == 0 {
				t.Errorf("app %s workflow %s has 0 executable cassette exchanges", entry.App, wf.ID)
			}
		}
	}

	if totalWorkflows != 37 {
		t.Fatalf("covered workflows = %d, want 37", totalWorkflows)
	}

	// If top30_workflows.json is present on the branch, enforce strict 1:1 parity.
	if wfRaw, err := os.ReadFile("top30_workflows.json"); err == nil {
		var wfDoc struct {
			Apps []struct {
				App       string `json:"app"`
				Workflows []struct {
					ID string `json:"id"`
				} `json:"workflows"`
			} `json:"apps"`
		}
		if err := json.Unmarshal(wfRaw, &wfDoc); err != nil {
			t.Fatalf("unmarshal top30_workflows.json: %v", err)
		}
		for _, a := range wfDoc.Apps {
			if !seenApps[a.App] {
				t.Errorf("top30_workflows.json app %q missing from top30_acceptance_cassettes.json", a.App)
			}
			for _, w := range a.Workflows {
				if !seenWorkflows[w.ID] {
					t.Errorf("top30_workflows.json workflow %q (%s) missing executable cassette coverage", w.ID, a.App)
				}
			}
		}
	}
}
