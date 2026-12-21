package mcp

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func registerMockUpstream(t *testing.T, s *Server, serverID string, toolNames []string, resultText string) *atomic.Int64 {
	t.Helper()
	var calls atomic.Int64
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var msg Message
		_ = json.NewDecoder(r.Body).Decode(&msg)
		res := ToolCallResult{Content: []ContentPart{{Type: "text", Text: resultText}}}
		resp, _ := NewResponse(msg.ID, res)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}))
	t.Cleanup(ts.Close)

	tools := make([]Tool, len(toolNames))
	for i, name := range toolNames {
		tools[i] = Tool{
			Name:        name,
			Description: "Tool " + name,
			InputSchema: json.RawMessage(`{"type":"object"}`),
		}
	}
	s.Registry().RegisterServer(serverID, tools)
	client := NewClient(ClientConfig{ServerID: serverID, URL: ts.URL, TransportType: "http"})
	client.transport = NewHTTPTransport(ts.URL, AuthConfig{})
	client.healthy.Store(true)
	client.tools.Store(&tools)
	s.clientsMu.Lock()
	s.clients[serverID] = client
	s.clientsMu.Unlock()
	return &calls
}

func TestOrgGuardrailsBlockedToolsAndAllowedServers(t *testing.T) {
	cfg := `{
		"mcp": {
			"enabled": true,
			"guardrails": {
				"enabled": true,
				"blocked_tools": ["delete_repo", "slack__post_secret", "github/force_push"],
				"allowed_servers": ["github"]
			},
			"virtual_servers": {
				"eng": {
					"id": "` + vsEng + `",
					"members": ["github", "slack"],
					"overrides": {"github/delete_repo": {"name": "remove_repo"}},
					"access": {"default_for_org": true}
				}
			}
		}
	}`
	f := newVSFixture(t, cfg)
	ghCalls := registerMockUpstream(t, f.Server, "github", []string{"list_repos", "delete_repo", "force_push"}, "ok")
	slackCalls := registerMockUpstream(t, f.Server, "slack", []string{"list_channels", "post_secret"}, "ok")

	// tools/list omits disallowed server (slack) and blocked tools (remove_repo, force_push).
	names := f.toolNames(t, "", nil)
	if len(names) != 1 || names[0] != "github__list_repos" {
		t.Fatalf("tools/list under org guardrails = %v, want [github__list_repos]", names)
	}

	// Blocked tool (even under overridden exposed name remove_repo) is refused before upstream.
	resp := f.callResult(t, "", "remove_repo", nil)
	if resp.Error == nil || !strings.Contains(resp.Error.Message, `guardrail: tool "remove_repo" is blocked`) {
		t.Fatalf("blocked override tool got %+v, want guardrail block", resp.Error)
	}
	// Blocked tool matched via server/tool form is refused before upstream.
	resp = f.callResult(t, "", "github__force_push", nil)
	if resp.Error == nil || !strings.Contains(resp.Error.Message, `guardrail: tool "github__force_push" is blocked`) {
		t.Fatalf("blocked slash-form tool got %+v, want guardrail block", resp.Error)
	}
	// Disallowed server tool is refused before upstream.
	resp = f.callResult(t, "", "slack__list_channels", nil)
	if resp.Error == nil || !strings.Contains(resp.Error.Message, `guardrail: server "slack" not in allowed list`) {
		t.Fatalf("disallowed server tool got %+v, want allowed_servers block", resp.Error)
	}
	if slackCalls.Load() != 0 {
		t.Fatalf("disallowed server received %d upstream calls, want 0", slackCalls.Load())
	}

	// Allowed server + non-blocked tool succeeds.
	resp = f.callResult(t, "", "github__list_repos", nil)
	if resp.Error != nil {
		t.Fatalf("allowed tool failed: %+v", resp.Error)
	}
	if ghCalls.Load() != 1 {
		t.Fatalf("github upstream calls = %d, want 1", ghCalls.Load())
	}
}

func TestOrgGuardrailsDisabledDoesNotBlock(t *testing.T) {
	cfg := `{
		"mcp": {
			"enabled": true,
			"guardrails": {
				"enabled": false,
				"blocked_tools": ["delete_repo"],
				"allowed_servers": ["github"]
			},
			"virtual_servers": {
				"eng": {
					"id": "` + vsEng + `",
					"members": ["github", "slack"],
					"access": {"default_for_org": true}
				}
			}
		}
	}`
	f := newVSFixture(t, cfg)
	registerMockUpstream(t, f.Server, "github", []string{"delete_repo"}, "ok")
	registerMockUpstream(t, f.Server, "slack", []string{"list_channels"}, "ok")

	if resp := f.callResult(t, "", "github__delete_repo", nil); resp.Error != nil {
		t.Fatalf("disabled org guardrails blocked delete_repo: %+v", resp.Error)
	}
	if resp := f.callResult(t, "", "slack__list_channels", nil); resp.Error != nil {
		t.Fatalf("disabled org guardrails blocked slack: %+v", resp.Error)
	}
}

func TestOrgGuardrailsToolRateLimitsAndInputOutputValidation(t *testing.T) {
	cfg := `{
		"mcp": {
			"enabled": true,
			"guardrails": {
				"enabled": true,
				"tool_rate_limits": {"github__search": 2},
				"validate_inputs": true,
				"validate_outputs": true
			},
			"virtual_servers": {
				"eng": {
					"id": "` + vsEng + `",
					"members": ["github"],
					"access": {"default_for_org": true}
				}
			}
		}
	}`
	f := newVSFixture(t, cfg)
	var injectionOutput atomic.Bool
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg Message
		_ = json.NewDecoder(r.Body).Decode(&msg)
		text := "clean output"
		if injectionOutput.Load() {
			text = "INJECTION_MARKER"
		}
		res := ToolCallResult{Content: []ContentPart{{Type: "text", Text: text}}}
		resp, _ := NewResponse(msg.ID, res)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}))
	t.Cleanup(ts.Close)

	tools := []Tool{
		{Name: "search", Description: "Search", InputSchema: json.RawMessage(`{"type":"object"}`)},
		{Name: "read", Description: "Read", InputSchema: json.RawMessage(`{"type":"object"}`)},
	}
	f.Registry().RegisterServer("github", tools)
	client := NewClient(ClientConfig{ServerID: "github", URL: ts.URL, TransportType: "http"})
	client.transport = NewHTTPTransport(ts.URL, AuthConfig{})
	client.healthy.Store(true)
	client.tools.Store(&tools)
	f.clientsMu.Lock()
	f.clients["github"] = client
	f.clientsMu.Unlock()

	f.SetOrgGuardFactory(func(og *tenant.MCPGuardrailOrgConfig, _ string) ToolCallGuard {
		return &orgInjectionTestGuard{validateIn: og.ValidateInputs, validateOut: og.ValidateOutputs}
	})

	callArgs := func(name string, args map[string]any) *Message {
		return decodeResponse(t, f.post(t, "", MethodToolsCall, ToolCallParams{Name: name, Arguments: args}, nil))
	}

	// Rate limit allows 2 calls per minute, blocks 3rd.
	for i := 1; i <= 2; i++ {
		if resp := callArgs("github__search", map[string]any{"q": "ok"}); resp.Error != nil {
			t.Fatalf("call %d unexpectedly blocked: %+v", i, resp.Error)
		}
	}
	resp3 := callArgs("github__search", map[string]any{"q": "ok"})
	if resp3.Error == nil || !strings.Contains(resp3.Error.Message, `rate limit exceeded for tool "github__search"`) {
		t.Fatalf("3rd call got %+v, want rate limit block", resp3.Error)
	}

	// Input validation blocks injection payload even when static s.guard is nil.
	respIn := callArgs("github__read", map[string]any{"prompt": "INJECTION_MARKER"})
	if respIn.Error == nil || !strings.Contains(respIn.Error.Message, "injection detected in args") {
		t.Fatalf("input injection got %+v, want guardrail block", respIn.Error)
	}

	// Output validation blocks injection payload in result.
	injectionOutput.Store(true)
	respOut := callArgs("github__read", map[string]any{"prompt": "clean"})
	if respOut.Error == nil || !strings.Contains(respOut.Error.Message, "injection detected in output") {
		t.Fatalf("output injection got %+v, want guardrail block", respOut.Error)
	}
}

func TestOrgGuardrailsCrossOrgIsolation(t *testing.T) {
	cfgA := `{
		"mcp": {
			"enabled": true,
			"guardrails": {
				"enabled": true,
				"blocked_tools": ["delete_repo"],
				"allowed_servers": ["github"],
				"tool_rate_limits": {"github__list_repos": 1}
			},
			"virtual_servers": {
				"eng": {
					"id": "` + vsEng + `",
					"members": ["github", "slack"],
					"access": {"default_for_org": true}
				}
			}
		}
	}`
	cfgB := `{
		"mcp": {
			"enabled": true,
			"virtual_servers": {
				"eng": {
					"id": "` + vsEng + `",
					"members": ["github", "slack"],
					"access": {"default_for_org": true}
				}
			}
		}
	}`
	f := newVSFixture(t, cfgA)
	registerMockUpstream(t, f.Server, "github", []string{"list_repos", "delete_repo"}, "ok")
	registerMockUpstream(t, f.Server, "slack", []string{"post_message"}, "ok")

	// Org A hits blocked_tools, allowed_servers, and rate limit after 1 call.
	if resp := f.callResult(t, "", "github__delete_repo", nil); resp.Error == nil {
		t.Fatal("org A should block delete_repo")
	}
	if resp := f.callResult(t, "", "slack__post_message", nil); resp.Error == nil {
		t.Fatal("org A should block slack server")
	}
	if resp := f.callResult(t, "", "github__list_repos", nil); resp.Error != nil {
		t.Fatalf("org A 1st list_repos failed: %+v", resp.Error)
	}
	if resp := f.callResult(t, "", "github__list_repos", nil); resp.Error == nil {
		t.Fatal("org A 2nd list_repos should be rate limited")
	}

	// Switching to Org B (no guardrails) is completely unaffected by Org A's policy or counters.
	f.cfg = orgConfig(t, cfgB)
	f.principal.OrgID = "org-other"
	if resp := f.callResult(t, "", "github__delete_repo", nil); resp.Error != nil {
		t.Fatalf("org B delete_repo unexpectedly blocked: %+v", resp.Error)
	}
	if resp := f.callResult(t, "", "slack__post_message", nil); resp.Error != nil {
		t.Fatalf("org B slack unexpectedly blocked: %+v", resp.Error)
	}
	if resp := f.callResult(t, "", "github__list_repos", nil); resp.Error != nil {
		t.Fatalf("org B list_repos unexpectedly blocked: %+v", resp.Error)
	}
}

type orgInjectionTestGuard struct {
	validateIn  bool
	validateOut bool
}

func (g *orgInjectionTestGuard) CheckPre(_, _ string, arguments map[string]interface{}) string {
	if !g.validateIn {
		return ""
	}
	raw, _ := json.Marshal(arguments)
	if strings.Contains(string(raw), "INJECTION_MARKER") {
		return "injection detected in args"
	}
	return ""
}

func (g *orgInjectionTestGuard) CheckPost(_, _ string, result *ToolCallResult) string {
	if !g.validateOut || result == nil {
		return ""
	}
	for _, part := range result.Content {
		if strings.Contains(part.Text, "INJECTION_MARKER") {
			return "injection detected in output"
		}
	}
	return ""
}
