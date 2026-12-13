package mcp

import (
	"context"
	"net/http/httptest"
	"strings"
	"testing"
)

// An approval is for the end user the held call acted for
// (X-Agentcc-End-User): the identical retry made for another end user, or
// for none, is not the call that was approved and is refused before anything
// reaches the upstream.

// callAs posts tools/call with params.arguments args, the approval id in
// _meta when it is set, and X-Agentcc-End-User endUser when it is set.
func (f *sendFixture) callAs(t *testing.T, endUser, name, args, approvalID string) *Message {
	t.Helper()
	params := `{"name":` + quotedJSON(t, name) + `,"arguments":` + args
	if approvalID != "" {
		params += `,"_meta":{"io.futureagi/approval_id":` + quotedJSON(t, approvalID) + `}`
	}
	params += `}`
	body := `{"jsonrpc":"2.0","id":7,"method":"tools/call","params":` + params + `}`
	req := httptest.NewRequest("POST", "/mcp", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("MCP-Session-Id", f.session)
	if endUser != "" {
		req.Header.Set(HeaderEndUser, endUser)
	}
	w := httptest.NewRecorder()
	f.HandlePost(w, req)
	return decodeResponse(t, w)
}

// approveFor holds the send call made for endUser and approves it, naming
// the approval's own args_hash as every approve must.
func (f *sendFixture) approveFor(t *testing.T, endUser, args string) string {
	t.Helper()
	id, argsHash := f.pendingApproval(t, f.callAs(t, endUser, "mail__send", args, ""))
	if got := f.sentArguments(t, "send"); len(got) != 0 {
		t.Fatalf("the held call reached the upstream: %q", got)
	}
	if _, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: f.principal.OrgID, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash}); err != nil {
		t.Fatal(err)
	}
	return id
}

func endUserFixture(t *testing.T) *sendFixture {
	t.Helper()
	f := newSendFixture(t)
	f.principal.EndUsers = true
	return f
}

const endUserArgs = `{"to":["ann@example.test"],"subject":"weekly"}`

func wantApprovalMismatch(t *testing.T, resp *Message, what string) {
	t.Helper()
	d := denial(t, resp)
	if d == nil || d.Code != "approval_mismatch" {
		t.Fatalf("%s: answer %s %+v, want approval_mismatch", what, resp.Result, d)
	}
}

// TestApprovalForOneEndUserIsRefusedForAnother: approved for cust_x, the
// identical retry for cust_y is approval_mismatch and nothing is sent; the
// same approval still sends the call for cust_x.
func TestApprovalForOneEndUserIsRefusedForAnother(t *testing.T) {
	f := endUserFixture(t)
	id := f.approveFor(t, "cust_x", endUserArgs)

	wantApprovalMismatch(t, f.callAs(t, "cust_y", "mail__send", endUserArgs, id), "the retry for another end user")
	if got := f.sentArguments(t, "send"); len(got) != 0 {
		t.Fatalf("the retry for another end user reached the upstream: %q", got)
	}

	if d := denial(t, f.callAs(t, "cust_x", "mail__send", endUserArgs, id)); d != nil {
		t.Fatalf("the approved retry for the same end user was refused: %+v", d)
	}
	if got := f.sentArguments(t, "send"); len(got) != 1 {
		t.Fatalf("the upstream got %d send calls, want 1", len(got))
	}
}

// TestApprovalForAnEndUserIsRefusedWithoutOne: approved for cust_x, the
// identical retry with no end user is approval_mismatch and nothing is sent.
func TestApprovalForAnEndUserIsRefusedWithoutOne(t *testing.T) {
	f := endUserFixture(t)
	id := f.approveFor(t, "cust_x", endUserArgs)
	wantApprovalMismatch(t, f.callAs(t, "", "mail__send", endUserArgs, id), "the retry with no end user")
	if got := f.sentArguments(t, "send"); len(got) != 0 {
		t.Fatalf("the retry with no end user reached the upstream: %q", got)
	}
}

// TestApprovalWithoutAnEndUserIsRefusedForOne: approved with no end user, the
// identical retry for cust_x is approval_mismatch and nothing is sent; the
// same approval still sends the call with no end user.
func TestApprovalWithoutAnEndUserIsRefusedForOne(t *testing.T) {
	f := endUserFixture(t)
	id := f.approveFor(t, "", endUserArgs)
	wantApprovalMismatch(t, f.callAs(t, "cust_x", "mail__send", endUserArgs, id), "the retry for an end user")
	if got := f.sentArguments(t, "send"); len(got) != 0 {
		t.Fatalf("the retry for an end user reached the upstream: %q", got)
	}
	if d := denial(t, f.callAs(t, "", "mail__send", endUserArgs, id)); d != nil {
		t.Fatalf("the approved retry with no end user was refused: %+v", d)
	}
	if got := f.sentArguments(t, "send"); len(got) != 1 {
		t.Fatalf("the upstream got %d send calls, want 1", len(got))
	}
}

// TestHeldCallWithARefusedEndUserCreatesNoApproval: an X-Agentcc-End-User
// the key may not send, or one without an end user's shape, is refused
// before an approval is created for it.
func TestHeldCallWithARefusedEndUserCreatesNoApproval(t *testing.T) {
	for name, tc := range map[string]struct {
		endUsers bool
		header   string
	}{
		"key without the end_users permission": {false, "cust_x"},
		"value without an end user's shape":    {true, "has space"},
	} {
		t.Run(name, func(t *testing.T) {
			f := newSendFixture(t)
			f.principal.EndUsers = tc.endUsers
			d := denial(t, f.callAs(t, tc.header, "mail__send", endUserArgs, ""))
			if d == nil || d.Code != CodeEndUserIdentityRequired {
				t.Fatalf("answer %+v, want %s", d, CodeEndUserIdentityRequired)
			}
			recs, err := f.approval.List(context.Background(), f.principal.OrgID, "")
			if err != nil {
				t.Fatal(err)
			}
			if len(recs) != 0 {
				t.Fatalf("an approval was created for a refused end user: %+v", recs)
			}
			if got := f.sentArguments(t, "send"); len(got) != 0 {
				t.Fatalf("the call reached the upstream: %q", got)
			}
		})
	}
}
