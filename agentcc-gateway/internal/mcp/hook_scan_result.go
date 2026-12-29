package mcp

import (
	"encoding/json"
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
func scanResult(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanResult)
	return s.Deps().Scanner.ScanResult(cc)
}

// scanResource is filled by the scanner to scan a resources/read result.
// Until then it does nothing. Keep observeHook as its first statement.
func scanResource(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanResource)
	if cc.legacy.readResult == nil {
		return nil
	}
	blocks := make([]ContentPart, 0, len(cc.legacy.readResult.Contents))
	for _, item := range cc.legacy.readResult.Contents {
		if item.Text != "" {
			blocks = append(blocks, ContentPart{Type: "text", Text: item.Text})
		}
	}
	if len(blocks) == 0 {
		return nil
	}
	return scanOutputBlocks(s, cc, &ToolCallResult{Content: blocks}, "resource_result_blocked")
}

// scanPrompt applies output guardrails to prompt messages.
func scanPrompt(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanPrompt)
	if cc.legacy.promptResult == nil {
		return nil
	}
	blocks := make([]ContentPart, 0, len(cc.legacy.promptResult.Messages))
	for _, msg := range cc.legacy.promptResult.Messages {
		if msg.Content.Text != "" {
			blocks = append(blocks, ContentPart{Type: "text", Text: msg.Content.Text})
		}
	}
	if len(blocks) == 0 {
		return nil
	}
	return scanOutputBlocks(s, cc, &ToolCallResult{Content: blocks}, "prompt_result_blocked")
}

func scanOutputBlocks(s *Server, cc *CallContext, synthetic *ToolCallResult, code string) *Denial {
	prev := cc.legacy.toolResult
	cc.legacy.toolResult = synthetic
	defer func() { cc.legacy.toolResult = prev }()
	d := s.Deps().Scanner.ScanResult(cc)
	if d != nil && code != "" {
		out := *d
		out.Code = code
		return &out
	}
	return d
}

// identityShaper is Deps.ResultShaper's default: results pass unchanged and
// nothing is spilled.
type identityShaper struct{}

func (identityShaper) Shape(_ *CallContext, result json.RawMessage) json.RawMessage { return result }
func (identityShaper) Read(*CallContext, string) (json.RawMessage, bool)            { return nil, false }
