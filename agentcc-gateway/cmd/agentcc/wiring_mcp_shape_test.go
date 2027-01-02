package main

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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

	// JSON-pointer projection on structuredContent & JSON text content (preserving arrays).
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

	// P2: Projecting /content/0 keeps content as a JSON array decodable into mcp.ToolCallResult!
	arrProjCC := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool:      mcp.ToolRef{ExposedName: "docs__multi", UpstreamName: "multi"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Shaping: &tenant.MCPShapingConfig{
				PerTool: map[string]*tenant.MCPShapingToolConfig{
					"docs/*": {Project: []string{"/content/0"}},
				},
			},
		}},
	}
	multiInput := json.RawMessage(`{"content":[{"type":"text","text":"first-keep"},{"type":"text","text":"second-secret"}],"isError":false}`)
	arrProjected := deps.ResultShaper.Shape(arrProjCC, multiInput)
	var decoded mcp.ToolCallResult
	if err := json.Unmarshal(arrProjected, &decoded); err != nil {
		t.Fatalf("projected /content/0 is not a valid ToolCallResult (array corrupted): %v, raw=%s", err, arrProjected)
	}
	if len(decoded.Content) != 1 || decoded.Content[0].Text != "first-keep" {
		t.Fatalf("projected /content/0 = %+v, want single text 'first-keep'", decoded.Content)
	}
	if strings.Contains(string(arrProjected), "second-secret") {
		t.Fatalf("projected /content/0 leaked second block: %s", arrProjected)
	}

	// P2: When no JSON pointer matches, return empty projection — NEVER leak unprojected fields!
	missProjCC := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "vault"},
		Tool:      mcp.ToolRef{ExposedName: "vault__get", UpstreamName: "get"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Shaping: &tenant.MCPShapingConfig{
				PerTool: map[string]*tenant.MCPShapingToolConfig{
					"vault/*": {Project: []string{"/nonexistent/field"}},
				},
			},
		}},
	}
	secretEnvelope := json.RawMessage(`{"content":[{"type":"text","text":"{\"password\":\"super-secret-value\"}"}],"isError":false}`)
	missOut := deps.ResultShaper.Shape(missProjCC, secretEnvelope)
	if strings.Contains(string(missOut), "super-secret-value") || strings.Contains(string(missOut), "password") {
		t.Fatalf("unmatched JSON pointer leaked MCP envelope content: %s", missOut)
	}
	secretPlain := json.RawMessage(`{"password":"super-secret-value"}`)
	missPlainOut := deps.ResultShaper.Shape(missProjCC, secretPlain)
	if string(missPlainOut) != `{}` {
		t.Fatalf("unmatched JSON pointer on plain JSON = %s, want {}", missPlainOut)
	}

	// Budget bytes truncation + 128-bit crypto/rand spill handle + strict org/token/endUser/virtualServer/run isolation.
	largeText := strings.Repeat("abcdefghij", 100) // 1000 bytes
	largeResult := json.RawMessage(`{"content":[{"type":"text","text":"` + largeText + `"}]}`)
	budgetCC := &mcp.CallContext{
		Principal:     mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-1"},
		VirtualServer: "vs_ops",
		EndUser:       "eu_alice",
		Upstream:      mcp.UpstreamRef{ServerID: "web"},
		Tool:          mcp.ToolRef{ExposedName: "web__fetch", UpstreamName: "fetch"},
		Agent:         models.AgentContext{RunID: "run-42"},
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

	// Extract spill URI from shaped evidence and verify 128-bit crypto/rand hex ID (P2).
	var ev shapedEvidence
	if err := json.Unmarshal(budgetCC.Evidence["shaped"], &ev); err != nil {
		t.Fatalf("shaped evidence unmarshal: %v", err)
	}
	if !ev.Truncated || !strings.HasPrefix(ev.SpillURI, resultHandlePrefix) {
		t.Fatalf("unexpected shaped evidence: %+v", ev)
	}
	idPart := strings.TrimPrefix(ev.SpillURI, resultHandlePrefix)
	if rawID, err := hex.DecodeString(idPart); err != nil || len(rawID) < 16 {
		t.Fatalf("spill ID %q is not >=128-bit hex (len=%d err=%v)", idPart, len(rawID), err)
	}

	// Same principal, token, end-user (including via EndUserHeader as on resources/read), virtual server, and run succeeds.
	readSame := &mcp.CallContext{
		Principal:     mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-1"},
		VirtualServer: "vs_ops",
		EndUserHeader: "eu_alice",
		Agent:         models.AgentContext{RunID: "run-42"},
	}
	spilled, ok := deps.ResultShaper.Read(readSame, ev.SpillURI)
	if !ok || !strings.Contains(string(spilled), largeText) {
		t.Fatalf("Read(same principal/endUserHeader/vs) ok=%v len=%d", ok, len(spilled))
	}

	// Different org / key / tokenID / endUser / virtualServer / run MUST all be refused!
	deniedCallers := []struct {
		name string
		cc   *mcp.CallContext
	}{
		{"other org", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-2", KeyID: "key-1", TokenID: "tok-1"}, VirtualServer: "vs_ops", EndUser: "eu_alice", Agent: models.AgentContext{RunID: "run-42"}}},
		{"other key", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-2", TokenID: "tok-1"}, VirtualServer: "vs_ops", EndUser: "eu_alice", Agent: models.AgentContext{RunID: "run-42"}}},
		{"other tokenID", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-2"}, VirtualServer: "vs_ops", EndUser: "eu_alice", Agent: models.AgentContext{RunID: "run-42"}}},
		{"other endUser", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-1"}, VirtualServer: "vs_ops", EndUser: "eu_bob", Agent: models.AgentContext{RunID: "run-42"}}},
		{"missing endUser", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-1"}, VirtualServer: "vs_ops", Agent: models.AgentContext{RunID: "run-42"}}},
		{"other virtualServer", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-1"}, VirtualServer: "vs_other", EndUser: "eu_alice", Agent: models.AgentContext{RunID: "run-42"}}},
		{"other run", &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1", TokenID: "tok-1"}, VirtualServer: "vs_ops", EndUser: "eu_alice", Agent: models.AgentContext{RunID: "run-99"}}},
	}
	for _, tc := range deniedCallers {
		if _, ok := deps.ResultShaper.Read(tc.cc, ev.SpillURI); ok {
			t.Fatalf("%s was allowed to read spilled result", tc.name)
		}
	}
}

func TestSpillStores_MemoryAndRedisQuotas(t *testing.T) {
	// P1-11: Strict global total-byte cap (128 MiB), per-org byte cap (16 MiB), and per-org entry cap (64).
	defMem := newMemorySpillStore(nil)
	if defMem.maxTotalBytes != 128<<20 || defMem.maxOrgBytes != 16<<20 || defMem.maxOrgEntries != 64 {
		t.Fatalf("unexpected default spill quotas: total=%d orgBytes=%d orgEntries=%d",
			defMem.maxTotalBytes, defMem.maxOrgBytes, defMem.maxOrgEntries)
	}

	now := time.Now()
	clock := func() time.Time { return now }
	mem := newMemorySpillStore(clock)
	mem.maxTotalBytes = 1000
	mem.maxOrgBytes = 600
	mem.maxOrgEntries = 3

	// Org A fills per-org byte cap (2 x 250 = 500 <= 600; third 250 -> 750 > 600 rejected!).
	payload250 := json.RawMessage(`"` + strings.Repeat("a", 248) + `"`)
	for i := 0; i < 2; i++ {
		if err := mem.Put(context.Background(), "a-"+strconv.Itoa(i), spillRecord{OrgID: "org-a", Raw: payload250}, time.Minute); err != nil {
			t.Fatalf("mem Put org-a %d: %v", i, err)
		}
	}
	if err := mem.Put(context.Background(), "a-over", spillRecord{OrgID: "org-a", Raw: payload250}, time.Minute); !errors.Is(err, errSpillQuotaExceeded) {
		t.Fatalf("mem Put org-a over byte cap = %v, want errSpillQuotaExceeded", err)
	}

	// Org B can still use its own quota up to global cap (500 + 250 + 250 = 1000), and global cap blocks Org C!
	if err := mem.Put(context.Background(), "b-0", spillRecord{OrgID: "org-b", Raw: payload250}, time.Minute); err != nil {
		t.Fatalf("mem Put org-b 0: %v", err)
	}
	if err := mem.Put(context.Background(), "b-1", spillRecord{OrgID: "org-b", Raw: payload250}, time.Minute); err != nil {
		t.Fatalf("mem Put org-b 1: %v", err)
	}
	if err := mem.Put(context.Background(), "c-0", spillRecord{OrgID: "org-c", Raw: json.RawMessage(`"x"`)}, time.Minute); !errors.Is(err, errSpillQuotaExceeded) {
		t.Fatalf("mem Put global byte cap = %v, want errSpillQuotaExceeded", err)
	}
	// Org A's existing entry must NOT have been evicted by Org C!
	if _, ok, err := mem.Get(context.Background(), "a-0"); err != nil || !ok {
		t.Fatalf("org-a entry evicted unexpectedly: ok=%v err=%v", ok, err)
	}
	// Advancing clock past TTL frees expired entries cleanly.
	now = now.Add(2 * time.Minute)
	if err := mem.Put(context.Background(), "c-after-ttl", spillRecord{OrgID: "org-c", Raw: payload250}, time.Minute); err != nil {
		t.Fatalf("mem Put after TTL expiry: %v", err)
	}

	// Redis spill store also enforces per-org entry and byte caps cleanly.
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr()})
	if err != nil {
		t.Fatalf("redisstate.NewClient: %v", err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	rStore := newRedisSpillStore(rc, "test:", clock)
	rStore.maxOrgEntries = 2
	rStore.maxOrgBytes = 600
	if err := rStore.Put(context.Background(), "r-1", spillRecord{OrgID: "org-a", Raw: payload250}, time.Minute); err != nil {
		t.Fatalf("redis Put r-1: %v", err)
	}
	if err := rStore.Put(context.Background(), "r-2", spillRecord{OrgID: "org-a", Raw: payload250}, time.Minute); err != nil {
		t.Fatalf("redis Put r-2: %v", err)
	}
	// Third entry exceeds maxOrgEntries=2.
	if err := rStore.Put(context.Background(), "r-3", spillRecord{OrgID: "org-a", Raw: json.RawMessage(`"x"`)}, time.Minute); !errors.Is(err, errSpillQuotaExceeded) {
		t.Fatalf("redis Put org-a over entry cap = %v, want errSpillQuotaExceeded", err)
	}
	// Org B is unaffected by Org A's quota.
	if err := rStore.Put(context.Background(), "rb-1", spillRecord{OrgID: "org-b", Raw: payload250}, time.Minute); err != nil {
		t.Fatalf("redis Put org-b: %v", err)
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
