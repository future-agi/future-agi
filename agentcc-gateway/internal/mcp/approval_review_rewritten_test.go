package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"runtime"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
)

// The console's store (futureagi agentcc/services/mcp_tool_call_ingestion.py,
// _sanitize_text) rewrites every NUL and every UTF-16 surrogate code point
// (U+D800 to U+DFFF) to U+FFFD, in an argument's keys and values alike. The
// stored call then no longer hashes to the approval's args_hash, so the
// console offers deny only; the gateway's review finds such arguments not
// shown. Go's JSON decoder already reads a lone surrogate escape, and a byte
// that is not UTF-8, as U+FFFD, so arguments it would have to read that way
// are not shown either.

// The arguments are given to reviewFields as written, not as
// CanonicalApprovalBytes would bind them, so a lone surrogate escape reaches
// the review.
func TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown(t *testing.T) {
	for _, tc := range []struct{ name, args string }{
		{"nul in a top-level key", `{"a":"x","na\u0000me":"y"}`},
		{"nul as a whole key", `{"\u0000":"x"}`},
		{"nul in a nested key", `{"o":{"na\u0000me":"x"}}`},
		{"nul in a key of a list's object", `{"l":[{"\u0000":"x"}]}`},
		{"nul in a key under an empty value", `{"o":{"na\u0000me":{}}}`},
		{"lone high surrogate in a key", `{"a\ud800":"x"}`},
		{"lone low surrogate in a key", `{"a\udc00":"x"}`},
		{"reversed pair in a key", `{"\udc00\ud800":"x"}`},
		{"lone high surrogate in a nested key", `{"o":{"\udbff":"x"}}`},
		{"lone high surrogate in a value", `{"a":"\ud800"}`},
		{"lone low surrogate in a value", `{"a":"\udfff"}`},
		{"reversed pair in a value", `{"a":"\udc00\ud800"}`},
		{"high surrogate before a letter", `{"a":"\ud800x"}`},
		{"high surrogate before another escape", `{"a":"\ud800\u0041"}`},
		{"high surrogate before a valid pair", `{"a":"\ud800\ud83d\ude00"}`},
		{"lone surrogate in a list", `{"a":["ok","\ud800"]}`},
		{"byte that is not UTF-8 in a key", "{\"a\xff\":\"x\"}"},
		{"byte that is not UTF-8 in a value", "{\"a\":\"x\xc3\"}"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := reviewFields(json.RawMessage(tc.args)); got != reviewNotShown {
				t.Fatalf("verdict for %q = %s, want %s", tc.args, got, reviewNotShown)
			}
		})
	}
}

// Keys and values the console's store keeps as they are stay approvable:
// ASCII, accented, an emoji (raw or as a valid surrogate pair escape), U+FFFD
// itself, a tab, and text that only spells a surrogate escape after an
// escaped backslash.
func TestReviewOfAKeyOrValueTheConsoleStoreKeepsIsApprovable(t *testing.T) {
	for _, tc := range []struct{ name, args string }{
		{"ascii key", `{"name":"x"}`},
		{"accented key", `{"café":"x"}`},
		{"accented key escaped", `{"caf\u00e9":"x"}`},
		{"emoji key", `{"` + "\U0001F600" + `":"x"}`},
		{"emoji key as a pair escape", `{"\ud83d\ude00":"x"}`},
		{"emoji value as a pair escape", `{"a":"\ud83d\ude00"}`},
		{"replacement character key", `{"` + "\ufffd" + `":"x"}`},
		{"replacement character key escaped", `{"\ufffd":"x"}`},
		{"replacement character value", `{"a":"\ufffd"}`},
		{"tab key", `{"a\tb":"x"}`},
		{"tab key escaped", `{"a\u0009b":"x"}`},
		{"escaped backslash before u", `{"a\\ud800":"\\udc00"}`},
		{"nested and listed keys", `{"l":[{"café":"x"}],"o":{"` + "\U0001F600" + `":1}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := reviewFields(json.RawMessage(tc.args)); got != reviewApprovable {
				t.Fatalf("verdict for %q = %s, want %s", tc.args, got, reviewApprovable)
			}
			canonical, err := CanonicalApprovalBytes([]byte(tc.args))
			if err != nil {
				t.Fatal(err)
			}
			if got := reviewFields(canonical); got != reviewApprovable {
				t.Fatalf("verdict for %s (bound as %s) = %s, want %s", tc.args, canonical, got, reviewApprovable)
			}
		})
	}
}

const vsRESTRewritten = "vs_01M4ZEB9E0J3AADR85Z4T4431R"

// newRESTSendFixture is newSendFixture with Mailgun added from the catalog
// as its FutureAGI REST connector (catalog_ref mailgun/futureagi-rest@<version>,
// served by the connectors runtime), its send_message held for a once
// approval on the in-memory approval store.
func newRESTSendFixture(t *testing.T) *sendFixture {
	t.Helper()
	_, file, _, _ := runtime.Caller(0)
	cat, err := connectors.LoadDir(filepath.Join(filepath.Dir(file), "..", "..", "catalog", "connectors"))
	if err != nil {
		t.Fatal(err)
	}
	app := cat.Records.App("mailgun")
	if app == nil {
		t.Fatal("no mailgun app in the catalog")
	}
	p := app.Provider("futureagi-rest")
	if p == nil {
		t.Fatal("mailgun has no futureagi-rest provider in the catalog")
	}
	var names []string
	for _, tl := range p.AllTools() {
		names = append(names, tl.Name)
	}
	f := newVSFixture(t, "")
	registerTools(f.Server, "mailgun", names...)
	store := &memApprovals{}
	codec, err := NewStateCodec([]string{"synthetic-rest-review-state-material-not-a-secret"}, false)
	if err != nil {
		t.Fatal(err)
	}
	manager := NewApprovalManager(store, codec, nil)
	deps := *f.Deps()
	deps.Approvals = manager
	f.SetDeps(deps)
	vs := map[string]any{"id": vsRESTRewritten, "title": "Mailgun", "members": []string{"mailgun"},
		"access":   map[string]any{"keys": []string{f.principal.KeyID}},
		"approval": map[string]any{"require": "listed", "tools": []string{"mailgun/send_message"}, "validity": "once", "ttl_seconds": 300}}
	servers := map[string]any{"mailgun": map[string]any{"url": "https://connectors.example/mailgun/mcp",
		"catalog_ref": "mailgun/futureagi-rest@" + p.Version}}
	raw, err := json.Marshal(map[string]any{"mcp": map[string]any{"servers": servers,
		"virtual_servers": map[string]any{"mailgun": vs}, "access": map[string]any{"default": "allow"}}})
	if err != nil {
		t.Fatal(err)
	}
	f.cfg = orgConfig(t, string(raw))
	return &sendFixture{vsFixture: f, store: store, approval: manager}
}

// reviewUpstreams are the held tools the decision tests call: a REST
// connector's tool and a tool of a plain MCP upstream.
var reviewUpstreams = []struct {
	name, tool string
	fixture    func(*testing.T) *sendFixture
}{
	{"rest connector", "mailgun__send_message", newRESTSendFixture},
	{"mcp upstream", "mail__send", newSendFixture},
}

// An approve of a held call with a NUL in an argument's key, at the top,
// nested, or in a list's object, is refused as not shown with the
// approval's own args_hash, as the console finds no stored call that hashes
// to it; a deny still works. This is the decision the admin route records.
func TestApproveOfAKeyTheConsoleStoreRewritesIsRefused(t *testing.T) {
	for _, up := range reviewUpstreams {
		for _, tc := range []struct{ name, args string }{
			{"top-level key", `{"to":"ann@example.test","na\u0000me":"x"}`},
			{"nested key", `{"to":"ann@example.test","headers":{"X-Na\u0000me":"x"}}`},
			{"key in a list's object", `{"to":"ann@example.test","attachments":[{"\u0000":"x"}]}`},
		} {
			t.Run(up.name+"/"+tc.name, func(t *testing.T) {
				f := up.fixture(t)
				id, argsHash := f.pendingApproval(t, f.callRaw(t, up.tool, tc.args, ""))
				org := f.principal.OrgID
				_, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: org, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash})
				if !errors.Is(err, ErrApprovalNotShown) {
					t.Fatalf("approve = %v, want %v", err, ErrApprovalNotShown)
				}
				rec, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: org, Decision: "deny", Actor: "synthetic-admin"})
				if err != nil || rec.Status != "denied" {
					t.Fatalf("deny after a refused approve = %+v, %v", rec, err)
				}
			})
		}
	}
}

// Keys the console's store keeps are approvable on either upstream.
func TestApproveOfAKeyTheConsoleStoreKeepsIsRecorded(t *testing.T) {
	for _, up := range reviewUpstreams {
		for _, tc := range []struct{ name, args string }{
			{"ascii key", `{"to":"ann@example.test","headers":{"X-Name":"x"}}`},
			{"accented key", `{"to":"ann@example.test","café":"x"}`},
			{"emoji key as a pair escape", `{"to":"ann@example.test","\ud83d\ude00":"x"}`},
			{"replacement character key", `{"to":"ann@example.test","\ufffd":"x"}`},
			{"tab key", `{"to":"ann@example.test","a\tb":"x"}`},
		} {
			t.Run(up.name+"/"+tc.name, func(t *testing.T) {
				f := up.fixture(t)
				id, argsHash := f.pendingApproval(t, f.callRaw(t, up.tool, tc.args, ""))
				rec, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: f.principal.OrgID, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash})
				if err != nil || rec.Status != "approved" {
					t.Fatalf("approve = %+v, %v", rec, err)
				}
			})
		}
	}
}
