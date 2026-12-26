package connectors

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type top30Manifest struct {
	Schema      string          `json:"schema"`
	Version     string          `json:"version"`
	UpdatedAt   string          `json:"updated_at"`
	Methodology string          `json:"methodology"`
	Apps        []top30AppEntry `json:"apps"`
}

type top30AppEntry struct {
	Rank           int             `json:"rank"`
	App            string          `json:"app"`
	Provider       string          `json:"provider"`
	ToolSourceKind string          `json:"tool_source_kind"`
	Workflows      []top30Workflow `json:"workflows"`
	Triggers       []string        `json:"triggers"`
	Cassette       string          `json:"cassette,omitempty"`
}

type top30Workflow struct {
	ID    string   `json:"id"`
	Name  string   `json:"name"`
	Tools []string `json:"tools"`
}

func TestTop30NamedWorkflowsPublishedAndValidAgainstCatalog(t *testing.T) {
	raw, err := os.ReadFile("top30_workflows.json")
	if err != nil {
		t.Fatalf("read top30_workflows.json: %v", err)
	}
	var doc top30Manifest
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("unmarshal top30_workflows.json: %v", err)
	}
	if doc.Schema != "connector-top30-workflows/v1" {
		t.Fatalf("schema = %q, want connector-top30-workflows/v1", doc.Schema)
	}
	if doc.Version == "" || doc.UpdatedAt == "" || doc.Methodology == "" {
		t.Fatal("version, updated_at, and methodology must be non-empty")
	}
	if len(doc.Apps) != 30 {
		t.Fatalf("top30_workflows.json has %d apps, want 30", len(doc.Apps))
	}

	cat, err := manifest.LoadDir(os.DirFS("."))
	if err != nil {
		t.Fatalf("LoadDir: %v", err)
	}

	seenApps := map[string]bool{}
	seenWorkflowIDs := map[string]bool{}
	sourceKinds := map[string]int{}
	triggerApps := map[string]bool{}

	for i, entry := range doc.Apps {
		if entry.Rank != i+1 {
			t.Errorf("entry %s rank = %d, want %d", entry.App, entry.Rank, i+1)
		}
		if seenApps[entry.App] {
			t.Errorf("duplicate app %q in top30_workflows.json", entry.App)
		}
		seenApps[entry.App] = true

		switch entry.ToolSourceKind {
		case "authored_rest", "generic_api", "runtime_mcp":
			sourceKinds[entry.ToolSourceKind]++
		default:
			t.Errorf("app %s has invalid tool_source_kind %q", entry.App, entry.ToolSourceKind)
		}

		app := cat.App(entry.App)
		if app == nil {
			t.Fatalf("app %q not found in catalog", entry.App)
		}
		if app.Lifecycle.Status != "active" {
			t.Errorf("app %q lifecycle status = %q, want active", entry.App, app.Lifecycle.Status)
		}
		prov := app.Provider(entry.Provider)
		if prov == nil {
			t.Fatalf("app %q missing provider %q", entry.App, entry.Provider)
		}

		toolSet := map[string]bool{}
		for _, tool := range prov.AllTools() {
			toolSet[tool.Name] = true
		}

		if len(entry.Workflows) == 0 {
			t.Errorf("app %q must declare at least one named workflow", entry.App)
		}
		for _, wf := range entry.Workflows {
			if wf.ID == "" || wf.Name == "" {
				t.Errorf("app %q has workflow with empty id or name", entry.App)
			}
			if seenWorkflowIDs[wf.ID] {
				t.Errorf("duplicate workflow id %q", wf.ID)
			}
			seenWorkflowIDs[wf.ID] = true
			if entry.ToolSourceKind == "authored_rest" || entry.ToolSourceKind == "generic_api" {
				if len(wf.Tools) == 0 {
					t.Errorf("REST/generic workflow %s (%s) must name at least one tool", wf.ID, entry.App)
				}
				for _, toolName := range wf.Tools {
					if !toolSet[toolName] {
						t.Errorf("workflow %s (%s/%s) references missing tool %q", wf.ID, entry.App, entry.Provider, toolName)
					}
				}
			}
		}

		provTriggers := map[string]bool{}
		if prov.Triggers != nil {
			for _, ev := range prov.Triggers.Events {
				provTriggers[ev.Event] = true
			}
		}
		for _, trig := range entry.Triggers {
			if !provTriggers[trig] {
				t.Errorf("app %s/%s declares trigger %q in top30_workflows.json not found in manifest", entry.App, entry.Provider, trig)
			}
			triggerApps[entry.App] = true
		}

		if entry.Cassette != "" {
			cPath := filepath.Clean(entry.Cassette)
			cBytes, err := os.ReadFile(cPath)
			if err != nil {
				t.Errorf("app %s cassette %s unreadable: %v", entry.App, cPath, err)
				continue
			}
			var parsed map[string]any
			if err := json.Unmarshal(cBytes, &parsed); err != nil {
				t.Errorf("app %s cassette %s invalid JSON: %v", entry.App, cPath, err)
			}
			if parsed["format"] != "agentcc-cassette/v1" {
				t.Errorf("app %s cassette %s format = %v, want agentcc-cassette/v1", entry.App, cPath, parsed["format"])
			}
		}
	}

	if sourceKinds["authored_rest"] == 0 || sourceKinds["generic_api"] == 0 || sourceKinds["runtime_mcp"] == 0 {
		t.Errorf("expected all three tool_source_kind buckets populated, got %+v", sourceKinds)
	}
	for _, wantTrigApp := range []string{"gmail", "jira", "slack", "github"} {
		if !triggerApps[wantTrigApp] {
			t.Errorf("expected trigger coverage for %q in top30_workflows.json", wantTrigApp)
		}
	}
}
