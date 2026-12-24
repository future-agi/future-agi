package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const limitedVS = "vs_01M4ZEB9E0J3AADR85Z4T4428X"

// tryToolFixture is an organization whose one virtual server, limitedVS, has
// tool call limits, with the shared limits and the call log attached.
type tryToolFixture struct {
	*w5HTTPFixture
	redis *redisstate.Client
	mu    sync.Mutex
	log   []map[string]any
}

func newTryToolFixture(t *testing.T, budgets string) *tryToolFixture {
	t.Helper()
	f := &tryToolFixture{w5HTTPFixture: w5Gateway(t)}
	rc, err := redisstate.NewClient(redisstate.Config{Address: os.Getenv("TEST_REDIS_ADDR"), DB: 14})
	if err != nil {
		t.Fatal(err)
	}
	f.redis = rc
	t.Cleanup(func() {
		if keys := f.counters(t); len(keys) > 0 {
			rc.Redis().Del(context.Background(), keys...)
		}
		rc.Close()
	})
	limits := mcp.NewToolLimits(redisstate.NewToolCallBudgetStore(rc))
	deps := *f.s.MCP().Deps()
	deps.RateLimiter, deps.ToolBudget = limits, limits
	deps.Events = func(kind string, payload any) {
		if kind != mcp.EventKindToolCall {
			return
		}
		var record map[string]any
		raw, _ := json.Marshal(payload)
		_ = json.Unmarshal(raw, &record)
		f.mu.Lock()
		defer f.mu.Unlock()
		f.log = append(f.log, record)
	}
	f.s.MCP().SetDeps(deps)
	f.storeLimitedServer(t, `"access":{"keys":["owner"]},"budgets":`+budgets, "")
	return f
}

// storeLimitedServer stores limitedVS with fields, and mcp settings if any.
func (f *tryToolFixture) storeLimitedServer(t *testing.T, fields, settings string) {
	t.Helper()
	putOrg(t, f.s, f.org, fmt.Sprintf(`{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"mock":{"url":%q}},`+
		`"virtual_servers":{"review":{"id":%q,"members":["mock"],%s}}%s}}`, f.upURL, limitedVS, fields, settings))
}

// counters are the organization's rate windows and run counters in Redis.
func (f *tryToolFixture) counters(t *testing.T) []string {
	t.Helper()
	var keys []string
	for _, prefix := range []string{"mrl:", "mtb:"} {
		found, err := f.redis.Redis().Keys(context.Background(), prefix+"{"+f.org+"}:*").Result()
		if err != nil {
			t.Fatal(err)
		}
		keys = append(keys, found...)
	}
	return keys
}

type tryToolAnswer struct {
	Error   string          `json:"error"`
	Code    string          `json:"code"`
	Rule    string          `json:"rule"`
	Content json.RawMessage `json:"content"`
}

// try is the console's Try a tool, through limitedVS.
func (f *tryToolFixture) try(t *testing.T) tryToolAnswer {
	t.Helper()
	return f.adminCall(t, `,"test_run":true`)
}

// adminCall is a call of the admin route, with more body fields if any.
func (f *tryToolFixture) adminCall(t *testing.T, more string) tryToolAnswer {
	t.Helper()
	body := fmt.Sprintf(`{"org_id":%q,"vs":%q,"name":"mock__delete_repo","arguments":{"repo":"synthetic"}%s}`, f.org, limitedVS, more)
	w := serve(f.s, "POST", "/-/mcp/test", body, "Bearer mcp-admin")
	if strings.Contains(w.Body.String(), `"metadata"`) {
		t.Errorf("test = %s, want no contract error object", w.Body.String())
	}
	var out tryToolAnswer
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || w.Code != 200 {
		t.Fatalf("test = %d %s", w.Code, w.Body.String())
	}
	return out
}

// callInRun is a call of the owner's key inside one agent run. It claims to be
// a test run wherever a caller could, which must gain it nothing.
func (f *tryToolFixture) callInRun(session string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", "/mcp/v/"+limitedVS+"?test_run=true", strings.NewReader(
		`{"jsonrpc":"2.0","id":2,"method":"tools/call","test_run":true,"params":{"name":"mock__delete_repo","test_run":true,"arguments":{"repo":"synthetic"},"_meta":{"test_run":true}}}`))
	for name, value := range map[string]string{
		"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
		"MCP-Protocol-Version": "2025-06-18", "Authorization": "Bearer w5-owner",
		"MCP-Session-Id": session, "x-agentcc-run-id": "synthetic-run", "test_run": "true",
	} {
		r.Header.Set(name, value)
	}
	w := httptest.NewRecorder()
	f.s.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// logged returns the call log.
func (f *tryToolFixture) logged() []map[string]any {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]map[string]any(nil), f.log...)
}

// A limit counts the calls of a key or a run. A test run has neither, so it
// runs and leaves every counter alone.
func TestTryAToolRunsBesideToolLimits(t *testing.T) {
	for _, tc := range []struct{ name, budgets, refusal string }{
		{"calls per minute of a key", `{"rpm_per_key":1}`, "tool_rate_limited"},
		{"calls per minute of a tool", `{"per_tool":{"mock/*":{"rpm":1}}}`, "tool_rate_limited"},
		{"calls per run", `{"max_tool_calls_per_run":1}`, "tool_budget_exhausted"},
		{"calls per run of a tool", `{"per_tool":{"mock/*":{"max_calls_per_run":1}}}`, "tool_budget_exhausted"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newTryToolFixture(t, tc.budgets)
			for i := 1; i <= 10; i++ {
				if got := f.try(t); got.Error != "" || got.Code != "" || len(got.Content) == 0 || f.count() != i {
					t.Fatalf("test call %d = %+v, %d upstream calls, want it to run", i, got, f.count())
				}
			}
			if keys := f.counters(t); len(keys) != 0 {
				t.Errorf("test calls wrote %v, want no counter", keys)
			}
			log := f.logged()
			if len(log) != 10 {
				t.Fatalf("the call log has %d entries, want 10", len(log))
			}
			for _, record := range log {
				if record["principal_kind"] != "admin" || record["outcome"] != "success" {
					t.Errorf("call log entry = %v, want an admin's successful call", record)
				}
			}
			// The key's own limit is whole, and still holds.
			session := f.session(t, "/mcp/v/"+limitedVS, "w5-owner")
			if w := f.callInRun(session); w.Code != 200 || strings.Contains(w.Body.String(), `"isError":true`) || f.count() != 11 {
				t.Fatalf("the key's first call = %d %s, %d upstream calls, want it to run", w.Code, w.Body.String(), f.count())
			}
			if len(f.counters(t)) == 0 {
				t.Error("the key's call wrote no counter")
			}
			if w := f.callInRun(session); !strings.Contains(w.Body.String(), tc.refusal) || f.count() != 11 {
				t.Fatalf("the key's second call = %d %s, %d upstream calls, want %s", w.Code, w.Body.String(), f.count(), tc.refusal)
			}
		})
	}
}

// A call of the admin route without the mark is refused as before: nothing says
// whom to count it for.
func TestAnAdminCallThatIsNoTestRunStaysLimited(t *testing.T) {
	for _, budgets := range []string{
		`{"rpm_per_key":1}`, `{"per_tool":{"mock/*":{"rpm":1}}}`,
		`{"max_tool_calls_per_run":1}`, `{"per_tool":{"mock/*":{"max_calls_per_run":1}}}`,
	} {
		t.Run(budgets, func(t *testing.T) {
			f := newTryToolFixture(t, budgets)
			for _, more := range []string{"", `,"test_run":false`} {
				if got := f.adminCall(t, more); got.Code != "policy_unavailable" || f.count() != 0 {
					t.Errorf("call with %q = %+v, %d upstream calls, want policy_unavailable", more, got, f.count())
				}
			}
		})
	}
}

// A limit of 0 closes the tool for everybody, a test run included.
func TestTryAToolIsRefusedByALimitOfZero(t *testing.T) {
	for _, tc := range []struct{ budgets, code, rule string }{
		{`{"rpm_per_key":0}`, "tool_denied", "budgets.rpm_per_key"},
		{`{"per_tool":{"mock/*":{"rpm":0}}}`, "tool_denied", "budgets.per_tool.mock/*.rpm"},
		{`{"max_tool_calls_per_run":0}`, "tool_budget_exhausted", "budgets.max_tool_calls_per_run"},
		{`{"per_tool":{"mock/*":{"max_calls_per_run":0}}}`, "tool_budget_exhausted", "budgets.per_tool.mock/*.max_calls_per_run"},
	} {
		t.Run(tc.budgets, func(t *testing.T) {
			f := newTryToolFixture(t, tc.budgets)
			got := f.try(t)
			if got.Code != tc.code || got.Rule != tc.rule {
				t.Errorf("test call = %+v, want %s by %s", got, tc.code, tc.rule)
			}
			if keys := f.counters(t); f.count() != 0 || len(keys) != 0 {
				t.Errorf("%d upstream calls and counters %v, want none", f.count(), keys)
			}
			if log := f.logged(); len(log) != 1 || log[0]["outcome"] != "denied" || log[0]["error_code"] != tc.code {
				t.Errorf("call log = %v, want one refusal with %s", log, tc.code)
			}
		})
	}
}

// Another tool's limit of 0 does not touch a test run.
func TestTryAToolBesideAnotherToolsLimit(t *testing.T) {
	f := newTryToolFixture(t, `{"per_tool":{"mock/other":{"max_calls_per_run":0,"rpm":0}}}`)
	if got := f.try(t); got.Code != "" || f.count() != 1 {
		t.Errorf("test run = %+v, want it to run", got)
	}
}

// The mark leaves out the limits' counters and no other rule.
func TestTryAToolKeepsEveryOtherRule(t *testing.T) {
	const limits = `"budgets":{"rpm_per_key":1,"max_tool_calls_per_run":1}`
	for _, tc := range []struct{ name, fields, settings, code string }{
		{"approval", `"approval":{"require":"listed","tools":["mock/*"]},` + limits, "", "approval_required"},
		{"access rule", `"access":{"rules":[{"deny":["mock/*"]}]},` + limits, "", "tool_denied"},
		{"guardrail", limits, `,"guardrails":{"enabled":true,"blocked_tools":["mock__delete_repo"]}`, "tool_call_blocked"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newTryToolFixture(t, `{}`)
			f.storeLimitedServer(t, tc.fields, tc.settings)
			if got := f.try(t); got.Code != tc.code || f.count() != 0 {
				t.Errorf("test run = %+v, %d upstream calls, want %s", got, f.count(), tc.code)
			}
			if log := f.logged(); len(log) != 1 || log[0]["outcome"] != "denied" {
				t.Errorf("call log = %v, want one refusal", log)
			}
		})
	}
}

// Only the admin token opens the route that takes the mark, and that token is
// no credential on the MCP endpoint.
func TestOnlyTheAdminTokenStartsATestRun(t *testing.T) {
	f := newTryToolFixture(t, `{"rpm_per_key":1}`)
	body := fmt.Sprintf(`{"org_id":%q,"vs":%q,"name":"mock__delete_repo","arguments":{},"test_run":true}`, f.org, limitedVS)
	for _, auth := range []string{"", "Bearer w5-owner"} {
		if w := serve(f.s, "POST", "/-/mcp/test", body, auth); w.Code != 401 {
			t.Errorf("test run with %q = %d %s, want 401", auth, w.Code, w.Body.String())
		}
	}
	if w := f.call("/mcp/v/"+limitedVS, "mcp-admin", "", ""); w.Code != 401 {
		t.Errorf("call with the admin token = %d %s, want 401", w.Code, w.Body.String())
	}
	if f.count() != 0 {
		t.Errorf("%d upstream calls, want none", f.count())
	}
}
