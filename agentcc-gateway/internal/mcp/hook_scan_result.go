package mcp

import (
	"bytes"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
)

// Step 18 of the tools/call chain, and the result scans of resources/read and
// prompts/get (chain.go).
const (
	hookScanResult   = "scanResult"
	hookScanResource = "scanResource"
	hookScanPrompt   = "scanPrompt"
)

// scanResult runs the guardrails on the upstream result (Deps.Scanner), then
// Deps.FlowControl.After and Deps.ResultShaper.Shape once flow control and result shaping are in.
//
// Default: today's guard post-check. Refusal: tool_result_blocked.
// Keep observeHook as its first statement.
// PolicyRecorder is an optional ToolPolicy extension notified after a tool call
// executes so 2-tool combo histories only record actually executed tools.
type PolicyRecorder interface {
	RecordExecuted(cc *CallContext) *Denial
}

func scanResult(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanResult)
	if rec, ok := s.Deps().ToolPolicy.(PolicyRecorder); ok {
		if d := rec.RecordExecuted(cc); d != nil {
			return d
		}
	}
	if d := s.Deps().Scanner.ScanResult(cc); d != nil {
		return d
	}
	if d := s.Deps().FlowControl.After(cc, cc.Result); d != nil {
		return d
	}
	if len(cc.Result) > 0 {
		if shaped := s.Deps().ResultShaper.Shape(cc, cc.Result); len(shaped) > 0 && !bytes.Equal(shaped, cc.Result) {
			cc.SetResult(shaped)
		}
	}
	return nil
}

// scanResource scans every string in a resources/read result and updates flow
// taint state so untrusted/PII resource reads taint the run.
func scanResource(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanResource)
	if cc.legacy.readResult == nil {
		return nil
	}
	if cc.legacy.resource != nil {
		cc.Upstream.ServerID = cc.legacy.resource.Server
	}
	if d := scanOutputPayload(s, cc, "resource_result_blocked"); d != nil {
		return d
	}
	return s.Deps().FlowControl.After(cc, cc.Result)
}

// scanPrompt scans every string in a prompts/get result and updates flow taint
// state so untrusted/PII prompt reads taint the run.
func scanPrompt(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanPrompt)
	if cc.legacy.promptResult == nil {
		return nil
	}
	if cc.legacy.prompt != nil {
		cc.Upstream.ServerID = cc.legacy.prompt.Server
	}
	if d := scanOutputPayload(s, cc, "prompt_result_blocked"); d != nil {
		return d
	}
	return s.Deps().FlowControl.After(cc, cc.Result)
}

// scanOutputPayload scans every decoded JSON string in a resource or prompt
// result. Typed content alone would miss strings in metadata, links, blobs,
// and unknown fields that the downstream client still receives.
func scanOutputPayload(s *Server, cc *CallContext, code string) *Denial {
	strs, err := protocol.Strings(cc.Result)
	if err != nil {
		cc.Guardrail.add(GuardVerdict{Checked: []string{CheckValidateOutputs}, Blocked: CheckValidateOutputs})
		d := rpcDenial(ErrCodeInvalidRequest, code, "guardrail: the result is not JSON")
		d.telemetryCode = code
		d.Layer = denialLayerPolicy
		return d
	}
	blocks := make([]ContentPart, len(strs))
	for i, str := range strs {
		blocks[i] = ContentPart{Type: "text", Text: str}
	}
	return scanOutputBlocks(s, cc, &ToolCallResult{Content: blocks, Raw: cc.Result}, code)
}

func scanOutputBlocks(s *Server, cc *CallContext, synthetic *ToolCallResult, code string) *Denial {
	prev := cc.legacy.toolResult
	cc.legacy.toolResult = synthetic
	defer func() { cc.legacy.toolResult = prev }()
	d := s.Deps().Scanner.ScanResult(cc)
	if d != nil && code != "" {
		out := *d
		out.Code = code
		out.telemetryCode = code
		out.Data = rewriteDenialDataCode(d.Data, code)
		if out.Layer == "" {
			out.Layer = denialLayerPolicy
		}
		return &out
	}
	return d
}

// rewriteDenialDataCode ensures pre-encoded denial data does not retain a stale
// "tool_result_blocked" code when blocking a resource or prompt result.
func rewriteDenialDataCode(raw json.RawMessage, code string) json.RawMessage {
	if len(raw) == 0 {
		return raw
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(raw, &obj); err == nil && obj != nil {
		changed := false
		for k, v := range obj {
			if k == "code" {
				var prev string
				if json.Unmarshal(v, &prev) == nil && prev == "tool_result_blocked" {
					if encoded, err := json.Marshal(code); err == nil {
						obj[k] = encoded
						changed = true
					}
				}
			} else if bytes.Contains(v, []byte(`"tool_result_blocked"`)) {
				if sub := rewriteDenialDataCode(v, code); len(sub) > 0 {
					obj[k] = sub
					changed = true
				}
			}
		}
		if changed {
			if updated, err := json.Marshal(obj); err == nil {
				return updated
			}
		}
		return raw
	}
	if bytes.Contains(raw, []byte("tool_result_blocked")) {
		return nil
	}
	return raw
}

// identityShaper is Deps.ResultShaper's default: results pass unchanged and
// nothing is spilled.
type identityShaper struct{}

func (identityShaper) Shape(_ *CallContext, result json.RawMessage) json.RawMessage { return result }
func (identityShaper) Read(*CallContext, string) (json.RawMessage, bool)            { return nil, false }
