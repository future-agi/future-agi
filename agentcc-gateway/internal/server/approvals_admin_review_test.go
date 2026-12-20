package server

import (
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// The admin-token decision route approves only what the console would list
// whole: the arguments the approval binds, every leaf of them, under the
// display caps (one line at most 2 KiB, all lines at most 16 KiB), recorded
// whole and unchanged for the console to read. The approve names the args_hash
// of the arguments shown; any other is refused as stale. Deny always works.

const reviewPath = "/mcp/v/vs_01M4ZEB9E0J3AADR85Z4T4428X"

// reviewCall makes the approval-gated call with arguments, and any extra
// request headers, and returns its pending approval id.
func (f *w5HTTPFixture) reviewCall(t *testing.T, session string, arguments map[string]any, headers map[string]string) string {
	t.Helper()
	params := map[string]any{"name": "mock__delete_repo", "arguments": arguments}
	b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params})
	r := httptest.NewRequest("POST", reviewPath, strings.NewReader(string(b)))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Accept", "application/json, text/event-stream")
	r.Header.Set("MCP-Protocol-Version", "2025-06-18")
	r.Header.Set("Authorization", "Bearer w5-owner")
	r.Header.Set("MCP-Session-Id", session)
	for k, v := range headers {
		r.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	f.s.httpServer.Handler.ServeHTTP(w, r)
	id := w5ApprovalID(t, w)
	if f.count() != 0 {
		t.Fatal("a pending call reached the upstream")
	}
	return id
}

// reviewRecord is the approval as the admin route lists it.
func (f *w5HTTPFixture) reviewRecord(t *testing.T, id string) map[string]any {
	t.Helper()
	w := serve(f.s, "GET", "/-/mcp/approvals/"+id+"?org_id="+f.org, "", "Bearer mcp-admin")
	var rec map[string]any
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &rec) != nil {
		t.Fatalf("get=%d %s", w.Code, w.Body.String())
	}
	if _, private := rec["review"]; private {
		t.Fatalf("the public record carries the private review verdict: %s", w.Body.String())
	}
	return rec
}

func (f *w5HTTPFixture) reviewDecide(id, decision, argsHash string) *httptest.ResponseRecorder {
	body := map[string]any{"org_id": f.org, "decision": decision, "actor": "synthetic-admin"}
	if argsHash != "" {
		body["args_hash"] = argsHash
	}
	b, _ := json.Marshal(body)
	return serve(f.s, "POST", "/-/mcp/approvals/"+id+"/decision", string(b), "Bearer mcp-admin")
}

func reviewRefused(t *testing.T, f *w5HTTPFixture, id string, w *httptest.ResponseRecorder, code string) {
	t.Helper()
	if w.Code != 409 || strings.TrimSpace(w.Body.String()) != fmt.Sprintf(`{"error":%q}`, code) {
		t.Fatalf("approve = %d %s, want 409 %s", w.Code, w.Body.String(), code)
	}
	if status := f.reviewRecord(t, id)["status"]; status != "pending" {
		t.Fatalf("a refused approve left the approval %v", status)
	}
}

// reviewDenies checks that deny still works on an approval an approve was
// refused for, with no args_hash.
func reviewDenies(t *testing.T, f *w5HTTPFixture, id string) {
	t.Helper()
	w := f.reviewDecide(id, "deny", "")
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"status":"denied"`) {
		t.Fatalf("deny = %d %s", w.Code, w.Body.String())
	}
}

func TestAdminRouteApprovesASmallCallWithItsArgsHash(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"repo": "synthetic", "owner": "ada@corp.example"}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	w := f.reviewDecide(id, "approve", hash)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"status":"approved"`) {
		t.Fatalf("approve = %d %s", w.Code, w.Body.String())
	}
	w5Schema(t, w)
}

func TestAdminRouteRefusesAnApproveWithoutTheArgsHash(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"repo": "synthetic"}, nil)
	w := f.reviewDecide(id, "approve", "")
	if w.Code != 400 {
		t.Fatalf("approve with no args_hash = %d %s, want 400", w.Code, w.Body.String())
	}
	if status := f.reviewRecord(t, id)["status"]; status != "pending" {
		t.Fatalf("approval = %v, want pending", status)
	}
}

func TestAdminRouteRefusesAnApproveWithAStaleArgsHash(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"repo": "synthetic"}, nil)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", strings.Repeat("b", 64)), "approval_args_stale")
	reviewDenies(t, f, id)
}

func TestAdminRouteRefusesAnApproveOfALeafOverTheDisplayCap(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"repo": strings.Repeat("x", 3000)}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")
	reviewDenies(t, f, id)
}

func TestAdminRouteRefusesAnApproveOfArgumentsOverTheTotalCap(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	args := map[string]any{"repo": "synthetic"}
	for i := 0; i < 17; i++ {
		args[fmt.Sprintf("k%02d", i)] = strings.Repeat("y", 1000)
	}
	id := f.reviewCall(t, session, args, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")
}

func TestAdminRouteCountsEscapedCharactersAndDeepPathsAgainstTheCap(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	// 400 zero-width spaces: 1200 bytes as sent, 2400 bytes as the console
	// shows them, each written as ​.
	id := f.reviewCall(t, session, map[string]any{"repo": strings.Repeat("​", 400)}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")

	// A small value under a JSON path longer than a line may be.
	var deep any = "v"
	for i := 0; i < 100; i++ {
		deep = map[string]any{fmt.Sprintf("deep_level_%03d_of_the_path", i): deep}
	}
	id = f.reviewCall(t, session, map[string]any{"repo": "synthetic", "options": deep}, nil)
	hash, _ = f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")
}

func TestAdminRouteRefusesAnApproveOfArgumentsNotRecordedInFull(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	// The call asks for metadata-only logging: its arguments are never
	// recorded, so the console cannot show them.
	id := f.reviewCall(t, session, map[string]any{"repo": "synthetic"}, map[string]string{privacy.LogContentHeader: "metadata"})
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_not_shown")
	reviewDenies(t, f, id)
}

func TestAdminRouteRefusesAnApproveOfArgumentsARedactorRewrites(t *testing.T) {
	r := privacy.New(privacy.ModePatterns, []privacy.PatternConfig{{Name: "email", Pattern: `[a-z]+@[a-z]+\.example`}})
	t.Cleanup(meter.Install(meter.New(meter.Options{Redactor: func(string) *privacy.Redactor { return r }})))
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	// The record keeps the address redacted: the console finds no stored
	// arguments that hash to the approval's fingerprint.
	id := f.reviewCall(t, session, map[string]any{"repo": "synthetic", "to": "ada@corp.example"}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_not_shown")

	// A redactor that leaves every value as it is hides nothing.
	id = f.reviewCall(t, session, map[string]any{"repo": "synthetic", "note": "<no address here> & more"}, nil)
	hash, _ = f.reviewRecord(t, id)["args_hash"].(string)
	if w := f.reviewDecide(id, "approve", hash); w.Code != 200 {
		t.Fatalf("approve of arguments the redactor leaves whole = %d %s", w.Code, w.Body.String())
	}
}

// The console reads characters with Unicode 14.0 tables: one assigned only
// later (U+31350, Unicode 15.0) is unassigned there and shown as a 12-byte
// escape, so 500 of them are over the leaf cap and the approve is refused.
func TestAdminRouteRefusesAnApproveOfCharactersNewerThanTheConsoleKnows(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"text": strings.Repeat("\U00031350", 500)}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")
	reviewDenies(t, f, id)
}

// The console shows a combining mark as its 6-byte escape: 500 strokes
// (U+0338) on one digit are over the leaf cap there, though only 1000 bytes
// raw, so the approve is refused.
func TestAdminRouteRefusesAnApproveOfCombiningMarksOverTheCap(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"amount": "1" + strings.Repeat("\u0338", 500)}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")
	reviewDenies(t, f, id)
}
