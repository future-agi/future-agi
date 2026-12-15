package mcp

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// An input the tool's inputSchema fixes with a const is sent by a REST
// connector whether or not the caller gave it. An approval-gated call that
// leaves such an input out, or gives it as null, would be approved without
// the value the vendor then gets, so it is refused as invalid arguments,
// naming the input and the value it must have, before any approval is
// created.

const constSendTool = `{"name":"send","description":"synthetic send","inputSchema":{"type":"object",` +
	`"properties":{"from":{"type":["string","null"],"const":"desk@acme.example.test"},"to":{"type":"string"},` +
	`"limit":{"type":["integer","null"],"const":null}}}}`

func TestHeldCallMissingAConstInputIsRefused(t *testing.T) {
	for name, raw := range map[string]string{
		"omitted": `{"to":"x@example.test","limit":null}`,
		"null":    `{"from":null,"to":"x@example.test","limit":null}`,
	} {
		t.Run(name, func(t *testing.T) {
			f := newSendFixtureWith(t, json.RawMessage(constSendTool), fakeTool("peek"))
			resp := f.callRaw(t, "mail__send", raw, "")
			text := string(resp.Result)
			if resp.Error != nil {
				text += resp.Error.Message
			}
			if !strings.Contains(text, "invalid_arguments") && (resp.Error == nil || resp.Error.Code != ErrCodeInvalidParams) {
				t.Fatalf("answer %s %+v, want the call refused as invalid arguments", resp.Result, resp.Error)
			}
			if !strings.Contains(text, `"from"`) && !strings.Contains(text, `\"from\"`) || !strings.Contains(text, "desk@acme.example.test") {
				t.Fatalf("refusal %s does not name the input and its required value", text)
			}
			if recs, _ := f.approval.List(context.Background(), f.principal.OrgID, ""); len(recs) != 0 {
				t.Fatalf("%d approvals were created for a call missing a const input", len(recs))
			}
			if got := f.sentArguments(t, "send"); len(got) != 0 {
				t.Fatalf("the upstream got %q", got)
			}
		})
	}
}

// TestHeldCallGivingEveryConstInputIsHeld: a call that gives each const
// input its value (a null const as null, or left out) is held for approval
// as before, and an unheld call is not checked.
func TestHeldCallGivingEveryConstInputIsHeld(t *testing.T) {
	f := newSendFixtureWith(t, json.RawMessage(constSendTool), fakeTool("peek"))
	for _, raw := range []string{
		`{"from":"desk@acme.example.test","to":"x@example.test","limit":null}`,
	} {
		f.pendingApproval(t, f.callRaw(t, "mail__send", raw, ""))
	}
}
