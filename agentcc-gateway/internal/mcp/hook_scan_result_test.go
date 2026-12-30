package mcp

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

type stubOutputGuard struct {
	needle string
}

func (g stubOutputGuard) CheckPre(string, string, map[string]interface{}) string { return "" }

func (g stubOutputGuard) CheckPost(_ string, _ string, result *ToolCallResult) string {
	if result == nil {
		return ""
	}
	for _, part := range result.Content {
		if strings.Contains(part.Text, g.needle) {
			return "blocked output containing " + g.needle
		}
	}
	return ""
}

type staleToolCodeScanner struct {
	data json.RawMessage
}

func (staleToolCodeScanner) ScanArgs(*CallContext) *Denial { return nil }

func (s staleToolCodeScanner) ScanResult(*CallContext) *Denial {
	d := rpcDenial(ErrCodeInvalidRequest, "tool_result_blocked", "guardrail: blocked output")
	d.telemetryCode = "tool_result_blocked"
	d.Data = s.data
	return d
}

func (staleToolCodeScanner) ScanList(_ *CallContext, tools []Tool) []Tool { return tools }

func TestScanResourceBlocksAndRewritesDenialCodes(t *testing.T) {
	t.Run("guard blocks string in resource metadata and restores prior toolResult", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetGuard(stubOutputGuard{needle: "SECRET-RESOURCE-PAYLOAD"})

		prevToolResult := &ToolCallResult{Content: []ContentPart{{Type: "text", Text: "prior"}}}
		cc := &CallContext{
			ctx:    context.Background(),
			Method: MethodResourcesRead,
			Result: json.RawMessage(`{"contents":[{"uri":"file:///a","text":"ok"}],"_meta":{"hidden":"SECRET-RESOURCE-PAYLOAD"}}`),
		}
		cc.legacy.toolResult = prevToolResult
		cc.legacy.resource = &RegisteredResource{Server: "srv-res"}
		cc.legacy.readResult = &ReadResourceResult{
			Contents: []ResourceContent{{URI: "file:///a", Text: "ok"}},
		}

		d := scanResource(s, cc)
		if d == nil {
			t.Fatal("scanResource returned nil, want denial")
		}
		if d.Code != "resource_result_blocked" {
			t.Fatalf("denial Code = %q, want resource_result_blocked", d.Code)
		}
		if d.codeForTelemetry() != "resource_result_blocked" {
			t.Fatalf("denial telemetryCode = %q, want resource_result_blocked", d.codeForTelemetry())
		}
		if cc.Upstream.ServerID != "srv-res" {
			t.Fatalf("cc.Upstream.ServerID = %q, want srv-res", cc.Upstream.ServerID)
		}
		if cc.legacy.toolResult != prevToolResult {
			t.Fatal("scanResource did not restore previous cc.legacy.toolResult")
		}
	})

	t.Run("custom scanner stale telemetryCode and Data are rewritten", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetDeps(Deps{Scanner: staleToolCodeScanner{
			data: json.RawMessage(`{"code":"tool_result_blocked","detail":"policy_match"}`),
		}})

		cc := &CallContext{
			ctx:    context.Background(),
			Method: MethodResourcesRead,
			Result: json.RawMessage(`{"contents":[{"uri":"file:///a","text":"blocked"}]}`),
		}
		cc.legacy.readResult = &ReadResourceResult{Contents: []ResourceContent{{URI: "file:///a", Text: "blocked"}}}

		d := scanResource(s, cc)
		if d == nil {
			t.Fatal("scanResource returned nil, want denial")
		}
		if d.Code != "resource_result_blocked" || d.telemetryCode != "resource_result_blocked" {
			t.Fatalf("denial Code=%q telemetryCode=%q, want resource_result_blocked", d.Code, d.telemetryCode)
		}
		if strings.Contains(string(d.Data), "tool_result_blocked") {
			t.Fatalf("denial Data retained stale tool_result_blocked: %s", d.Data)
		}
		var data map[string]string
		if err := json.Unmarshal(d.Data, &data); err != nil {
			t.Fatalf("unmarshal Data %s: %v", d.Data, err)
		}
		if data["code"] != "resource_result_blocked" || data["detail"] != "policy_match" {
			t.Fatalf("rewritten Data = %v, want code=resource_result_blocked detail=policy_match", data)
		}
	})

	t.Run("non-JSON result is blocked with resource_result_blocked", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		cc := &CallContext{
			ctx:    context.Background(),
			Method: MethodResourcesRead,
			Result: json.RawMessage(`not-json`),
		}
		cc.legacy.readResult = &ReadResourceResult{}
		d := scanResource(s, cc)
		if d == nil || d.Code != "resource_result_blocked" || d.codeForTelemetry() != "resource_result_blocked" {
			t.Fatalf("non-JSON scanResource denial = %+v, want resource_result_blocked", d)
		}
	})

	t.Run("nil readResult skips scanning", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetDeps(Deps{Scanner: staleToolCodeScanner{}})
		cc := &CallContext{ctx: context.Background(), Method: MethodResourcesRead}
		if d := scanResource(s, cc); d != nil {
			t.Fatalf("scanResource with nil readResult = %+v, want nil", d)
		}
	})
}

func TestScanPromptBlocksAndRewritesDenialCodes(t *testing.T) {
	t.Run("guard blocks string in prompt messages", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetGuard(stubOutputGuard{needle: "INJECTED-PROMPT-TEXT"})

		cc := &CallContext{
			ctx:    context.Background(),
			Method: MethodPromptsGet,
			Result: json.RawMessage(`{"description":"safe","messages":[{"role":"user","content":{"type":"text","text":"INJECTED-PROMPT-TEXT"}}]}`),
		}
		cc.legacy.prompt = &RegisteredPrompt{Server: "srv-prompt"}
		cc.legacy.promptResult = &GetPromptResult{Description: "safe"}

		d := scanPrompt(s, cc)
		if d == nil {
			t.Fatal("scanPrompt returned nil, want denial")
		}
		if d.Code != "prompt_result_blocked" {
			t.Fatalf("denial Code = %q, want prompt_result_blocked", d.Code)
		}
		if d.codeForTelemetry() != "prompt_result_blocked" {
			t.Fatalf("denial telemetryCode = %q, want prompt_result_blocked", d.codeForTelemetry())
		}
		if cc.Upstream.ServerID != "srv-prompt" {
			t.Fatalf("cc.Upstream.ServerID = %q, want srv-prompt", cc.Upstream.ServerID)
		}
	})

	t.Run("custom scanner stale telemetryCode and nested Data are rewritten", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetDeps(Deps{Scanner: staleToolCodeScanner{
			data: json.RawMessage(`{"code":"tool_result_blocked","error":{"code":"tool_result_blocked"}}`),
		}})

		cc := &CallContext{
			ctx:    context.Background(),
			Method: MethodPromptsGet,
			Result: json.RawMessage(`{"messages":[]}`),
		}
		cc.legacy.promptResult = &GetPromptResult{}

		d := scanPrompt(s, cc)
		if d == nil {
			t.Fatal("scanPrompt returned nil, want denial")
		}
		if d.Code != "prompt_result_blocked" || d.telemetryCode != "prompt_result_blocked" {
			t.Fatalf("denial Code=%q telemetryCode=%q, want prompt_result_blocked", d.Code, d.telemetryCode)
		}
		if strings.Contains(string(d.Data), "tool_result_blocked") {
			t.Fatalf("denial Data retained stale tool_result_blocked: %s", d.Data)
		}
	})

	t.Run("non-object stale Data is cleared", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetDeps(Deps{Scanner: staleToolCodeScanner{
			data: json.RawMessage(`"tool_result_blocked"`),
		}})

		cc := &CallContext{
			ctx:    context.Background(),
			Method: MethodPromptsGet,
			Result: json.RawMessage(`{"messages":[]}`),
		}
		cc.legacy.promptResult = &GetPromptResult{}

		d := scanPrompt(s, cc)
		if d == nil {
			t.Fatal("scanPrompt returned nil, want denial")
		}
		if strings.Contains(string(d.Data), "tool_result_blocked") {
			t.Fatalf("denial Data retained stale tool_result_blocked: %s", d.Data)
		}
	})

	t.Run("nil promptResult skips scanning", func(t *testing.T) {
		s := NewServer(ServerConfig{})
		t.Cleanup(s.Close)
		s.SetDeps(Deps{Scanner: staleToolCodeScanner{}})
		cc := &CallContext{ctx: context.Background(), Method: MethodPromptsGet}
		if d := scanPrompt(s, cc); d != nil {
			t.Fatalf("scanPrompt with nil promptResult = %+v, want nil", d)
		}
	})
}
