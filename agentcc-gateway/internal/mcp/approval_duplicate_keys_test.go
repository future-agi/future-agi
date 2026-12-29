package mcp

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// Arguments that name a member twice, at any depth, are refused before any
// approval is created: a display and a vendor could each read a different
// copy.

// duplicateKeyArguments name a member twice, at the top or at any depth.
var duplicateKeyArguments = map[string]string{
	"top level":          `{"to":["ann@example.test"],"to":["marker-hidden-5c1d@example.test"]}`,
	"nested object":      `{"msg":{"to":"ann@example.test","subject":"hi","to":"marker-hidden-5c1d@example.test"}}`,
	"object in an array": `{"list":[{"v":1},{"email":"a@example.test","email":"marker-hidden-5c1d@example.test"}]}`,
	"deep":               `{"a":{"b":{"c":[[{"d":{"e":1,"e":"marker-hidden-5c1d"}}]]}}}`,
	"escaped spelling":   `{"to":"ann@example.test","\u0074o":"marker-hidden-5c1d@example.test"}`,
}

// TestHeldCallWithADuplicateKeyIsRefused: over /mcp, arguments that name a
// member twice are refused before an approval is created (the request
// bounds refuse the whole message), and nothing reaches the upstream.
func TestHeldCallWithADuplicateKeyIsRefused(t *testing.T) {
	for name, raw := range duplicateKeyArguments {
		t.Run(name, func(t *testing.T) {
			f := newSendFixture(t)
			resp := f.callRaw(t, "mail__send", raw, "")
			if resp.Error == nil {
				t.Fatalf("answer %s, want the call refused", resp.Result)
			}
			if strings.Contains(string(resp.Result)+resp.Error.Message, "marker-hidden-5c1d") {
				t.Fatalf("the refusal repeats a value: %s %s", resp.Result, resp.Error.Message)
			}
			if recs, _ := f.approval.List(context.Background(), f.principal.OrgID, ""); len(recs) != 0 {
				t.Fatalf("%d approvals were created for arguments with a duplicate key", len(recs))
			}
			if got := f.sentArguments(t, "send"); len(got) != 0 {
				t.Fatalf("the upstream got %q", got)
			}
		})
	}
}

// TestApprovalCheckRefusesDuplicateKeys: the approval step itself refuses
// arguments that name a member twice as invalid arguments (-32602), saying
// so without repeating a value, and creates no approval; whichever transport
// brought the call, what an approval shows can never differ from what is
// sent.
func TestApprovalCheckRefusesDuplicateKeys(t *testing.T) {
	for name, raw := range duplicateKeyArguments {
		t.Run(name, func(t *testing.T) {
			store := &memApprovals{}
			codec, err := NewStateCodec([]string{"synthetic-o29-state-material-not-a-secret"}, false)
			if err != nil {
				t.Fatal(err)
			}
			m := NewApprovalManager(store, codec, nil)
			cc := w5Call("org-dup")
			cc.Args = json.RawMessage(raw)
			d := m.Check(cc)
			if d == nil || d.Code != "invalid_arguments" || d.RPCCode != ErrCodeInvalidParams {
				t.Fatalf("Check = %+v, want an invalid_arguments refusal with -32602", d)
			}
			if !strings.Contains(d.Message, "twice") || strings.Contains(d.Message, "marker-hidden-5c1d") {
				t.Fatalf("refusal %q: want it to say a member is named twice, without a value", d.Message)
			}
			if len(store.rows) != 0 {
				t.Fatalf("%d approvals were created", len(store.rows))
			}
			if string(cc.Args) != raw {
				t.Fatalf("a refused call's arguments were rewritten to %s", cc.Args)
			}
		})
	}
}

// TestCanonicalApprovalArgsRefusesDuplicateKeys: the hash function itself
// refuses a member named twice at any depth (also when one spelling is
// escaped), and keeps accepting names that differ in case or that repeat
// only in different objects.
func TestCanonicalApprovalArgsRefusesDuplicateKeys(t *testing.T) {
	for _, raw := range []string{
		`{"a":1,"a":1}`,
		`{"a":{"x":1,"x":2}}`,
		`{"a":[{"x":1},{"x":1,"x":1}]}`,
		`{"a":1,"a":2}`,
		`{"a":1,"\u0061":2}`,
	} {
		if _, err := CanonicalApprovalArgs(json.RawMessage(raw)); err == nil {
			t.Errorf("accepted %s", raw)
		}
	}
	for _, raw := range []string{`{"a":1,"A":2}`, `{"a":{"a":1},"b":{"a":1}}`, `{"a":[{"x":1},{"x":1}]}`} {
		if _, err := CanonicalApprovalArgs(json.RawMessage(raw)); err != nil {
			t.Errorf("refused %s: %v", raw, err)
		}
	}
}
