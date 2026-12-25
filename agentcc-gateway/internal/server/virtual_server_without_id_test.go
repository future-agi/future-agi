package server

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	approveAll = `"approval":{"require":"listed","tools":["mock/*"]}`
	onePerMin  = `"budgets":{"rpm_per_key":1}`
	forOwner   = `"members":["mock"],"access":{"keys":["owner"]}`
)

// storeVirtualServers replaces the org's virtual servers with raw, a JSON object.
func (f *w5HTTPFixture) storeVirtualServers(t *testing.T, raw string) {
	t.Helper()
	putOrg(t, f.s, f.org, fmt.Sprintf(`{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"mock":{"url":%q}},"virtual_servers":%s}}`, f.upURL, raw))
}

// limitCalls gives the fixture the shared tool limits.
func (f *w5HTTPFixture) limitCalls(t *testing.T) {
	t.Helper()
	rc, err := redisstate.NewClient(redisstate.Config{Address: os.Getenv("TEST_REDIS_ADDR"), DB: 14})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if keys, _ := rc.Redis().Keys(context.Background(), "mrl:{"+f.org+"}:*").Result(); len(keys) > 0 {
			rc.Redis().Del(context.Background(), keys...)
		}
		rc.Close()
	})
	deps := *f.s.MCP().Deps()
	deps.RateLimiter = mcp.NewToolLimits(redisstate.NewToolCallBudgetStore(rc))
	f.s.MCP().SetDeps(deps)
}

func (f *w5HTTPFixture) approve(t *testing.T, id string) {
	t.Helper()
	body := fmt.Sprintf(`{"org_id":%q,"decision":"approve","actor":"synthetic-admin","args_hash":%q}`, f.org, f.argsHash(t, id))
	if w := serve(f.s, "POST", "/-/mcp/approvals/"+id+"/decision", body, "Bearer mcp-admin"); w.Code != 200 {
		t.Fatalf("decision = %d %s", w.Code, w.Body.String())
	}
}

// toolNames are the tools a session lists at path.
func (f *w5HTTPFixture) toolNames(t *testing.T, path, session string) []string {
	t.Helper()
	w := w5Request(f.s, "POST", path, `{"jsonrpc":"2.0","id":3,"method":"tools/list"}`, "w5-owner", session)
	var body struct {
		Result struct {
			Tools []struct {
				Name string `json:"name"`
			} `json:"tools"`
		} `json:"result"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != 200 {
		t.Fatalf("tools/list = %d %s", w.Code, w.Body.String())
	}
	names := []string{}
	for _, tool := range body.Result.Tools {
		names = append(names, tool.Name)
	}
	return names
}

func wantRan(t *testing.T, f *w5HTTPFixture, w *httptest.ResponseRecorder, calls int) {
	t.Helper()
	if w.Code != 200 || strings.Contains(w.Body.String(), `"isError":true`) || f.count() != calls {
		t.Fatalf("call = %d, %d upstream calls, want it to run as number %d: %s", w.Code, f.count(), calls, w.Body.String())
	}
}

func wantRefused(t *testing.T, f *w5HTTPFixture, w *httptest.ResponseRecorder, code string, calls int) {
	t.Helper()
	if !strings.Contains(w.Body.String(), code) || f.count() != calls {
		t.Fatalf("call = %d, %d upstream calls, want %s and %d: %s", w.Code, f.count(), code, calls, w.Body.String())
	}
}

func TestVirtualServersWithoutAnIDKeepTheirOwnApprovals(t *testing.T) {
	f := w5Gateway(t)
	f.storeVirtualServers(t, `{"eng":{`+forOwner+`,`+approveAll+`},"ops":{"id":"",`+forOwner+`,`+approveAll+`}}`)
	eng, ops := f.session(t, "/mcp/v/eng", "w5-owner"), f.session(t, "/mcp/v/ops", "w5-owner")

	id := w5ApprovalID(t, f.call("/mcp/v/eng", "w5-owner", eng, ""))
	rec, err := f.manager.Get(context.Background(), f.org, id)
	if err != nil || rec.VirtualServerID != "eng" {
		t.Fatalf("approval is for %q, %v; want eng", rec.VirtualServerID, err)
	}
	f.approve(t, id)
	wantRefused(t, f, f.call("/mcp/v/ops", "w5-owner", ops, id), "approval_mismatch", 0)
	wantRan(t, f, f.call("/mcp/v/eng", "w5-owner", eng, id), 1)
	w5ApprovalID(t, f.call("/mcp/v/ops", "w5-owner", ops, ""))

	// Another organization with a virtual server of the same name.
	other := w5Gateway(t)
	other.storeVirtualServers(t, `{"eng":{`+forOwner+`,`+approveAll+`}}`)
	id = w5ApprovalID(t, f.call("/mcp/v/eng", "w5-owner", eng, ""))
	f.approve(t, id)
	session := other.session(t, "/mcp/v/eng", "w5-owner")
	wantRefused(t, other, other.call("/mcp/v/eng", "w5-owner", session, id), "approval_mismatch", 0)
}

func TestVirtualServersWithoutAnIDKeepTheirOwnLimits(t *testing.T) {
	f, other := w5Gateway(t), w5Gateway(t)
	f.limitCalls(t)
	other.limitCalls(t)
	f.storeVirtualServers(t, `{"eng":{`+forOwner+`,`+onePerMin+`},"ops":{`+forOwner+`,`+onePerMin+`}}`)
	other.storeVirtualServers(t, `{"eng":{`+forOwner+`,`+onePerMin+`}}`)

	eng, ops := f.session(t, "/mcp/v/eng", "w5-owner"), f.session(t, "/mcp/v/ops", "w5-owner")
	wantRan(t, f, f.call("/mcp/v/eng", "w5-owner", eng, ""), 1)
	wantRefused(t, f, f.call("/mcp/v/eng", "w5-owner", eng, ""), "tool_rate_limited", 1)
	wantRan(t, f, f.call("/mcp/v/ops", "w5-owner", ops, ""), 2)
	session := other.session(t, "/mcp/v/eng", "w5-owner")
	wantRan(t, other, other.call("/mcp/v/eng", "w5-owner", session, ""), 1)
}

// alpha has no id, and beta's id is alpha's name.
func TestAVirtualServerWhoseNameIsAnotherOnesID(t *testing.T) {
	const alpha, beta = "/mcp", "/mcp/v/alpha"
	logs := &lockedAsyncLogBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	servers := func(id, rules string) string {
		return `{"alpha":{` + id + forOwner + `,` + rules + `},` +
			`"beta":{"id":"alpha",` + forOwner + `,` + rules + `}}`
	}

	t.Run("approvals", func(t *testing.T) {
		f := w5Gateway(t)
		f.storeVirtualServers(t, servers("", approveAll))
		onAlpha, onBeta := f.session(t, alpha, "w5-owner"), f.session(t, beta, "w5-owner")
		before := len(logs.String())
		wantRefused(t, f, f.call(alpha, "w5-owner", onAlpha, ""), "policy_unavailable", 0)
		if line := logs.String()[before:]; !strings.Contains(line, "check=approval") || !strings.Contains(line, "virtual_server=alpha") {
			t.Errorf("log = %q, want the approval check and alpha", line)
		}
		id := w5ApprovalID(t, f.call(beta, "w5-owner", onBeta, ""))
		f.approve(t, id)
		wantRefused(t, f, f.call(alpha, "w5-owner", onAlpha, id), "policy_unavailable", 0)
		wantRan(t, f, f.call(beta, "w5-owner", onBeta, id), 1)
	})

	t.Run("tools and access", func(t *testing.T) {
		f := w5Gateway(t)
		f.storeVirtualServers(t, `{"alpha":{`+forOwner+`,"tools":{"exclude":["mock/*"]}},"beta":{"id":"alpha",`+forOwner+`}}`)
		onAlpha, onBeta := f.session(t, alpha, "w5-owner"), f.session(t, beta, "w5-owner")
		if names := f.toolNames(t, alpha, onAlpha); len(names) != 0 {
			t.Errorf("alpha lists %v, want none", names)
		}
		if names := f.toolNames(t, beta, onBeta); len(names) != 1 {
			t.Errorf("beta lists %v, want its one tool", names)
		}
		// A key that only alpha's access names is not served at beta's address.
		f.storeVirtualServers(t, `{"alpha":{`+forOwner+`},"beta":{"id":"alpha","members":["mock"],"access":{"keys":["other"]}}}`)
		wantRefused(t, f, f.call(beta, "w5-owner", onBeta, ""), "virtual server not found", 0)
	})

	t.Run("limits", func(t *testing.T) {
		f := w5Gateway(t)
		f.limitCalls(t)
		f.storeVirtualServers(t, servers("", onePerMin))
		onAlpha, onBeta := f.session(t, alpha, "w5-owner"), f.session(t, beta, "w5-owner")
		before := len(logs.String())
		wantRefused(t, f, f.call(alpha, "w5-owner", onAlpha, ""), "policy_unavailable", 0)
		if line := logs.String()[before:]; !strings.Contains(line, "check=limits") || !strings.Contains(line, "virtual_server=alpha") {
			t.Errorf("log = %q, want the limits check and alpha", line)
		}
		wantRan(t, f, f.call(beta, "w5-owner", onBeta, ""), 1)
	})

	t.Run("alpha gets its own id", func(t *testing.T) {
		f := w5Gateway(t)
		f.storeVirtualServers(t, servers(`"id":"vs_01M4ZEB9E0J3AADR85Z4T4428X",`, approveAll))
		session := f.session(t, alpha, "w5-owner")
		id := w5ApprovalID(t, f.call(alpha, "w5-owner", session, ""))
		f.approve(t, id)
		wantRan(t, f, f.call(alpha, "w5-owner", session, id), 1)
	})
}
