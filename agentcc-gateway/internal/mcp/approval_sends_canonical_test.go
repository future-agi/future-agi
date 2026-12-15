package mcp

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

// What an approval binds is what goes out: an approval-gated call that is
// approved is forwarded with params.arguments exactly the canonical
// serialization CanonicalApprovalArgs hashed into the approval's args_hash,
// never the model's own spelling of the arguments.

// memApprovals is an in-memory ApprovalStore for one test.
type memApprovals struct {
	mu   sync.Mutex
	rows map[string][]byte
}

func (s *memApprovals) Create(_ context.Context, key, _ string, raw []byte, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.rows == nil {
		s.rows = map[string][]byte{}
	}
	s.rows[key] = append([]byte(nil), raw...)
	return nil
}
func (s *memApprovals) Load(_ context.Context, key string) ([]byte, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	raw, ok := s.rows[key]
	return raw, ok, nil
}
func (s *memApprovals) CompareSwap(_ context.Context, key string, old, next []byte, _ time.Time) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !bytes.Equal(s.rows[key], old) {
		return false, nil
	}
	s.rows[key] = append([]byte(nil), next...)
	return true, nil
}
func (s *memApprovals) List(context.Context, string) ([][]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out [][]byte
	for _, raw := range s.rows {
		out = append(out, raw)
	}
	return out, nil
}
func (s *memApprovals) ListPage(ctx context.Context, idx, _ string, _ int) ([][]byte, string, error) {
	rows, err := s.List(ctx, idx)
	return rows, "", err
}

const vsSendCanonical = "vs_01M4ZEB9E0J3AADR85Z4T4431A"

// sendFixture is the virtual-server fixture with a loopback upstream "mail"
// serving send (held for a once approval) and peek (not held), and the
// approval manager the wiring installs, on an in-memory store.
type sendFixture struct {
	*vsFixture
	up       *fakeUpstream
	store    *memApprovals
	approval *ApprovalManager
}

func newSendFixture(t *testing.T) *sendFixture {
	t.Helper()
	return newSendFixtureWith(t, fakeTool("send"), fakeTool("peek"))
}

// newSendFixtureWith is newSendFixture with the upstream serving tools.
func newSendFixtureWith(t *testing.T, tools ...json.RawMessage) *sendFixture {
	t.Helper()
	f := newVSFixture(t, "")
	up := newFakeUpstream(t, "/mcp", func(u *fakeUpstream) {
		u.tools = tools
	})
	f.RegisterClient(connectFake(t, up, ClientConfig{ServerID: "mail"}))
	store := &memApprovals{}
	codec, err := NewStateCodec([]string{"synthetic-o29-state-material-not-a-secret"}, false)
	if err != nil {
		t.Fatal(err)
	}
	manager := NewApprovalManager(store, codec, nil)
	deps := *f.Deps()
	deps.Approvals = manager
	f.SetDeps(deps)
	vs := map[string]any{"id": vsSendCanonical, "title": "Mail", "members": []string{"mail"},
		"access":   map[string]any{"keys": []string{f.principal.KeyID}},
		"approval": map[string]any{"require": "listed", "tools": []string{"mail/send"}, "validity": "once", "ttl_seconds": 300}}
	raw, err := json.Marshal(map[string]any{"mcp": map[string]any{
		"servers":         map[string]any{"mail": map[string]any{"url": "https://mail.example.test/mcp"}},
		"virtual_servers": map[string]any{"mail": vs}, "access": map[string]any{"default": "allow"}}})
	if err != nil {
		t.Fatal(err)
	}
	f.cfg = orgConfig(t, string(raw))
	return &sendFixture{vsFixture: f, up: up, store: store, approval: manager}
}

// callRaw posts tools/call with params.arguments written by hand (args is
// sent byte for byte), and with the approval id in _meta when it is set.
func (f *sendFixture) callRaw(t *testing.T, name, args, approvalID string) *Message {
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
	w := httptest.NewRecorder()
	f.HandlePost(w, req)
	return decodeResponse(t, w)
}

func quotedJSON(t *testing.T, s string) string {
	t.Helper()
	raw, err := json.Marshal(s)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// sentArguments is params.arguments, byte for byte, of each tools/call the
// upstream got for tool.
func (f *sendFixture) sentArguments(t *testing.T, tool string) []string {
	t.Helper()
	var out []string
	for _, r := range f.up.requests(MethodToolsCall) {
		var p struct {
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
		}
		if err := json.Unmarshal(r.Params, &p); err != nil {
			t.Fatalf("upstream params %s: %v", r.Params, err)
		}
		if p.Name == tool {
			out = append(out, string(p.Arguments))
		}
	}
	return out
}

// pendingApproval is the approval_id and args_hash of the approval a call
// was held for.
func (f *sendFixture) pendingApproval(t *testing.T, resp *Message) (string, string) {
	t.Helper()
	d := denial(t, resp)
	if d == nil || d.Code != "approval_required" {
		t.Fatalf("answer %s %+v, want an in-band approval_required", resp.Result, d)
	}
	meta, _ := d.Metadata.(map[string]any)
	id, _ := meta["approval_id"].(string)
	if id == "" {
		t.Fatalf("approval_required carries no approval_id: %+v", d.Metadata)
	}
	recs, err := f.approval.List(context.Background(), f.principal.OrgID, "pending")
	if err != nil {
		t.Fatal(err)
	}
	for _, rec := range recs {
		if rec.ID == id {
			return id, rec.ArgsHash
		}
	}
	t.Fatalf("no pending approval %s among %d", id, len(recs))
	return "", ""
}

func argsDigest(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

// TestApprovedCallSendsTheCanonicalArguments: arguments with reordered keys,
// whitespace and \u escapes are held, approved and retried as the model
// spelled them; the upstream gets the canonical serialization, whose SHA-256
// is the approval's args_hash, and not the model's bytes.
func TestApprovedCallSendsTheCanonicalArguments(t *testing.T) {
	f := newSendFixture(t)
	raw := "{ \"to\" : [ \"ann@example.test\" ,\n \"bob@example.test\" ],\n" +
		"  \"subject\": \"Caf\\u00e9 \\u003cweekly\\u003e\",  \"meta\": {\"z\": 1, \"a\": {\"y\": true, \"b\": null}},\n" +
		"  \"n\": 9007199254740993, \"note\": \"zero\\u200bwidth \\u202e bidi\" }"
	// Go's json.Marshal: keys sorted, no whitespace, numbers as written,
	// é and U+200B/U+202E as UTF-8, <, > and & escaped.
	want := `{"meta":{"a":{"b":null,"y":true},"z":1},"n":9007199254740993,"note":"zero` + "\u200b" + `width ` + "\u202e" +
		` bidi","subject":"Café \u003cweekly\u003e","to":["ann@example.test","bob@example.test"]}`
	if h, err := CanonicalApprovalArgs(json.RawMessage(raw)); err != nil || h != argsDigest(want) {
		t.Fatalf("CanonicalApprovalArgs = %s, %v; want the SHA-256 of %s", h, err, want)
	}

	id, argsHash := f.pendingApproval(t, f.callRaw(t, "mail__send", raw, ""))
	if argsHash != argsDigest(want) {
		t.Fatalf("args_hash %s is not the SHA-256 of the canonical arguments %s", argsHash, argsDigest(want))
	}
	if got := f.sentArguments(t, "send"); len(got) != 0 {
		t.Fatalf("the held call reached the upstream: %q", got)
	}
	if _, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: f.principal.OrgID, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash}); err != nil {
		t.Fatal(err)
	}
	resp := f.callRaw(t, "mail__send", raw, id)
	if d := denial(t, resp); d != nil {
		t.Fatalf("the approved retry was refused: %+v", d)
	}
	got := f.sentArguments(t, "send")
	if len(got) != 1 {
		t.Fatalf("the upstream got %d send calls, want 1", len(got))
	}
	if got[0] != want {
		t.Fatalf("the upstream got arguments\n %s\nwant the canonical\n %s", got[0], want)
	}
	if argsDigest(got[0]) != argsHash {
		t.Fatalf("what was sent hashes to %s, not the approval's args_hash %s", argsDigest(got[0]), argsHash)
	}
}

// TestApprovedCallWithNoArgumentsSendsAnEmptyObject: a held call with no
// arguments binds {} and sends {}.
func TestApprovedCallWithNoArgumentsSendsAnEmptyObject(t *testing.T) {
	f := newSendFixture(t)
	id, argsHash := f.pendingApproval(t, f.callRaw(t, "mail__send", "{ }", ""))
	if argsHash != argsDigest("{}") {
		t.Fatalf("args_hash %s, want the hash of {}", argsHash)
	}
	if _, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: f.principal.OrgID, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash}); err != nil {
		t.Fatal(err)
	}
	if d := denial(t, f.callRaw(t, "mail__send", "{ }", id)); d != nil {
		t.Fatalf("the approved retry was refused: %+v", d)
	}
	if got := f.sentArguments(t, "send"); len(got) != 1 || got[0] != "{}" {
		t.Fatalf("the upstream got %q, want one call with {}", got)
	}
}

// TestUnheldCallArgumentsAreForwardedAsGiven: a call no approval holds is
// forwarded as before.
func TestUnheldCallArgumentsAreForwardedAsGiven(t *testing.T) {
	f := newSendFixture(t)
	if d := denial(t, f.callRaw(t, "mail__peek", `{"b":1,"a":2}`, "")); d != nil {
		t.Fatalf("peek was refused: %+v", d)
	}
	if got := f.sentArguments(t, "peek"); len(got) != 1 || got[0] != `{"b":1,"a":2}` {
		t.Fatalf("the upstream got %q, want the arguments as given", got)
	}
}
