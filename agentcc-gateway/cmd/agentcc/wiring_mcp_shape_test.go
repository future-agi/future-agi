package main

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestInitMCPShape_ProjectBudgetAndSpillIsolation(t *testing.T) {
	deps := &mcp.Deps{}
	cfg := &config.Config{MCP: config.MCPConfig{Enabled: true}}
	if err := initMCPShape(&wiringDeps{cfg: cfg}, deps); err != nil {
		t.Fatalf("initMCPShape: %v", err)
	}
	if deps.ResultShaper == nil {
		t.Fatal("initMCPShape did not install Deps.ResultShaper")
	}

	// Zero-config org: passes result unchanged.
	raw := json.RawMessage(`{"content":[{"type":"text","text":"hello world"}]}`)
	zeroCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Tool:      mcp.ToolRef{ExposedName: "docs__get"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{Enabled: true}},
	}
	if got := deps.ResultShaper.Shape(zeroCC, raw); string(got) != string(raw) {
		t.Fatalf("zero-config Shape altered result: %s", got)
	}

	// JSON-pointer projection on structuredContent & JSON text content.
	projCC := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "crm"},
		Tool:      mcp.ToolRef{ExposedName: "crm__list_users", UpstreamName: "list_users"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Shaping: &tenant.MCPShapingConfig{
				PerTool: map[string]*tenant.MCPShapingToolConfig{
					"crm/*": {Project: []string{"/items/*/id", "/meta/total"}},
				},
			},
		}},
	}
	input := json.RawMessage(`{"content":[{"type":"text","text":"{\"items\":[{\"id\":\"u1\",\"secret\":\"x\"},{\"id\":\"u2\",\"secret\":\"y\"}],\"meta\":{\"total\":2,\"debug\":\"drop\"},\"extra\":true}"}],"isError":false}`)
	projected := deps.ResultShaper.Shape(projCC, input)
	if strings.Contains(string(projected), "secret") || strings.Contains(string(projected), "debug") || strings.Contains(string(projected), "extra") {
		t.Fatalf("projected result retained unprojected fields: %s", projected)
	}
	if !strings.Contains(string(projected), "u1") || !strings.Contains(string(projected), "u2") {
		t.Fatalf("projected result missing projected IDs: %s", projected)
	}

	// Budget bytes truncation + spill handle + strict principal/run isolation on Read.
	largeText := strings.Repeat("abcdefghij", 100) // 1000 bytes
	largeResult := json.RawMessage(`{"content":[{"type":"text","text":"` + largeText + `"}]}`)
	budgetCC := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "web"},
		Tool:      mcp.ToolRef{ExposedName: "web__fetch", UpstreamName: "fetch"},
		Agent:     models.AgentContext{RunID: "run-42"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Shaping: &tenant.MCPShapingConfig{
				PerTool: map[string]*tenant.MCPShapingToolConfig{
					"web/*": {BudgetBytes: intPtr(320)},
				},
			},
		}},
	}
	shaped := deps.ResultShaper.Shape(budgetCC, largeResult)
	if len(shaped) > 320 {
		t.Fatalf("shaped result len = %d, want <= 320: %s", len(shaped), shaped)
	}

	// Extract spill URI from shaped evidence.
	var ev shapedEvidence
	if err := json.Unmarshal(budgetCC.Evidence["shaped"], &ev); err != nil {
		t.Fatalf("shaped evidence unmarshal: %v", err)
	}
	if !ev.Truncated || !strings.HasPrefix(ev.SpillURI, resultHandlePrefix) {
		t.Fatalf("unexpected shaped evidence: %+v", ev)
	}

	// Same principal & run reads the full spilled result.
	spilled, ok := deps.ResultShaper.Read(budgetCC, ev.SpillURI)
	if !ok || !strings.Contains(string(spilled), largeText) {
		t.Fatalf("Read(same principal) ok=%v len=%d", ok, len(spilled))
	}

	// Different org / key / run MUST be refused.
	otherOrg := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-2", KeyID: "key-1"},
		Agent:     models.AgentContext{RunID: "run-42"},
	}
	if _, ok := deps.ResultShaper.Read(otherOrg, ev.SpillURI); ok {
		t.Fatal("other org was allowed to read spilled result")
	}
	otherKey := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-2"},
		Agent:     models.AgentContext{RunID: "run-42"},
	}
	if _, ok := deps.ResultShaper.Read(otherKey, ev.SpillURI); ok {
		t.Fatal("other key was allowed to read spilled result")
	}
	otherRun := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		Agent:     models.AgentContext{RunID: "run-99"},
	}
	if _, ok := deps.ResultShaper.Read(otherRun, ev.SpillURI); ok {
		t.Fatal("other run was allowed to read spilled result")
	}
}

func TestMCPResultShaper_ConcurrentRace(t *testing.T) {
	shaper := newMCPResultShaper(nil, time.Minute, 1<<20)
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			cc := &mcp.CallContext{
				Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-r", KeyID: "k1"},
				Upstream:  mcp.UpstreamRef{ServerID: "web"},
				Tool:      mcp.ToolRef{ExposedName: "web__get", UpstreamName: "get"},
				OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
					Shaping: &tenant.MCPShapingConfig{
						PerTool: map[string]*tenant.MCPShapingToolConfig{
							"*": {BudgetBytes: intPtr(256)},
						},
					},
				}},
			}
			_ = shaper.Shape(cc, json.RawMessage(`{"content":[{"type":"text","text":"`+strings.Repeat("x", 600)+`"}]}`))
		}()
	}
	wg.Wait()
}
