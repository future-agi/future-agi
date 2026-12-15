package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const adminGuardBearer = "Bearer run-admin"

func adminGuardServer(t *testing.T, prefix string, client *redisstate.Client) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = "run-admin"
	cfg.Redis.Prefix = prefix
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	s := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil, client)
	releaseTestServer(t, s)
	s.ready.Store(true)
	return s
}

func assertAdminGuardError(t *testing.T, w *httptest.ResponseRecorder, status int, code string) {
	t.Helper()
	if w.Code != status {
		t.Fatalf("%s = %d %s; want %d (%s)", t.Name(), w.Code, w.Body, status, code)
	}
	var response models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &response); err != nil || response.Error.Code != code || response.Error.Type == "" {
		t.Fatalf("error = %s (decode: %v); want typed %s", w.Body, err, code)
	}
}

func assertAdminGuardState(t *testing.T, w *httptest.ResponseRecorder, want string) {
	t.Helper()
	if w.Code != http.StatusOK {
		t.Fatalf("guard response = %d %s; want 200 %s", w.Code, w.Body, want)
	}
	// Compare all keys, including the null envelope cap and empty stop reason.
	var gotDoc, wantDoc map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &gotDoc); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(want), &wantDoc); err != nil {
		t.Fatal(err)
	}
	if len(gotDoc) != len(wantDoc) {
		t.Fatalf("guard response = %s; want %s", w.Body, want)
	}
	for key, expected := range wantDoc {
		if got, ok := gotDoc[key]; !ok || got != expected {
			t.Fatalf("guard response = %s; want %s", w.Body, want)
		}
	}
}

func TestAdminRunGuardRequiresAdminAndValidRun(t *testing.T) {
	s := adminGuardServer(t, "", nil)
	for _, endpoint := range []struct{ method, action string }{
		{"GET", "guard"}, {"POST", "stop"}, {"POST", "resume"},
	} {
		t.Run(endpoint.action, func(t *testing.T) {
			path := "/-/orgs/org-a/runs/run-1/" + endpoint.action
			config := serve(s, "PUT", "/-/orgs/org-a/config", `{}`, "")
			if got := serve(s, endpoint.method, path, "", ""); got.Code != config.Code || got.Body.String() != config.Body.String() {
				t.Fatalf("unauthenticated run endpoint = %d %s; want config endpoint response %d %s", got.Code, got.Body, config.Code, config.Body)
			}
			assertAdminGuardError(t, serve(s, endpoint.method, "/-/orgs/org-a/runs/bad%20run/"+endpoint.action+"?run_id=run-1", "", adminGuardBearer), http.StatusBadRequest, "invalid_run_id")
			assertAdminGuardError(t, serve(s, endpoint.method, path, "", adminGuardBearer), http.StatusServiceUnavailable, "run_guard_unavailable")
		})
	}
}

func TestAdminRunGuardTreatsEscapedRunAsOneParameter(t *testing.T) {
	prefix := fmt.Sprintf("test:run-guard-escaping:%d:", time.Now().UnixNano())
	s := adminGuardServer(t, prefix, r7AgentRedis(t, prefix))
	for _, tc := range []struct{ id, escaped string }{
		{"team/review", "team%2Freview"}, {".", "%2E"}, {"..", "%2E%2E"},
		{"/./", "%2F.%2F"}, {"team/../review", "team%2F..%2Freview"},
		{"../../../../v1/models", "..%2F..%2F..%2F..%2Fv1%2Fmodels"},
	} {
		t.Run(tc.escaped, func(t *testing.T) {
			path := "/-/orgs/org-a/runs/" + tc.escaped + "/"
			config := serve(s, "PUT", "/-/orgs/org-a/config", `{}`, "")
			if w := serve(s, "POST", path+"stop", "", ""); w.Code != config.Code || w.Body.String() != config.Body.String() {
				t.Errorf("unauthenticated escaped run = %d %s; want %d %s", w.Code, w.Body, config.Code, config.Body)
			}
			stop := serve(s, "POST", path+"stop?org_id=other&run_id=wrong", "", adminGuardBearer)
			assertAdminGuardState(t, stop, fmt.Sprintf(`{"org_id":"org-a","run_id":%q,"stopped":true,"stop_reason":"stopped_by_admin","calls":0,"max_calls":null,"on_breach":"stop","paused":false}`, tc.id))
			read := serve(s, "GET", path+"guard", "", adminGuardBearer)
			assertAdminGuardState(t, read, stop.Body.String())
			assertAdminGuardState(t, serve(s, "POST", path+"resume", "", adminGuardBearer), fmt.Sprintf(`{"org_id":"org-a","run_id":%q,"stopped":false,"stop_reason":"","calls":0,"max_calls":null,"on_breach":"stop","paused":false}`, tc.id))
		})
	}
}

func TestAdminRunGuardKeepsCanonicalRouteBoundaries(t *testing.T) {
	s := adminGuardServer(t, "", nil)
	for _, path := range []string{
		"/-/orgs/org-a/runs/team/review/guard", "/-/orgs/org-a/runs/run/guard/",
		"/-/orgs/org-a/runs/../guard", "/-/orgs/org-a/runs/./guard",
		"/-/orgs/org%2Fa/runs/run/guard", "/-/orgs/%2E%2E/runs/run/guard",
		"/-/orgs/org-a%2Fruns/run/guard", "/-/%6Frgs/org-a/runs/run/guard",
		"/-/orgs/org-a/runs/run/%67uard", "/-/orgs/org-a/runs/run%2Fguard",
	} {
		if w := serve(s, "GET", path, "", adminGuardBearer); w.Code != http.StatusNotFound {
			t.Errorf("GET %s = %d %s; want 404", path, w.Code, w.Body)
		}
	}
	assertAdminGuardError(t, serve(s, "GET", "/-/orgs/org-a/runs/%252F/guard", "", adminGuardBearer), http.StatusBadRequest, "invalid_run_id")
	assertAdminGuardError(t, serve(s, "PUT", "/-/orgs/org-a/runs/team%2Freview/guard", "", adminGuardBearer), http.StatusMethodNotAllowed, "method_not_allowed")
}

func TestAdminRunGuardRejectsMalformedStopReasons(t *testing.T) {
	s := adminGuardServer(t, "", nil)
	for _, body := range []string{
		`{"reason":""}`, `{"reason":"has spaces"}`, `{"reason":"invalid/character"}`, `{"reason":"café"}`,
		`{"reason":"` + strings.Repeat("x", 65) + `"}`, `{"reason":true}`, `{"reason":null}`, `null`, `[]`,
		`{"other":"x"}`, `{"Reason":"x"}`, `{"reason":"x","reason":"y"}`, `{"reason":"good"}{}`, `{"reason":`,
		" \n\t",
	} {
		w := serve(s, "POST", "/-/orgs/org-a/runs/run-1/stop", body, adminGuardBearer)
		if w.Code != http.StatusBadRequest {
			t.Errorf("stop with %q = %d %s; want 400", body, w.Code, w.Body)
		}
	}
}

func TestAdminRunGuardStopsAndResumesRun(t *testing.T) {
	prefix := fmt.Sprintf("test:run-guard:%d:", time.Now().UnixNano())
	client := r7AgentRedis(t, prefix)
	s := adminGuardServer(t, prefix, client)
	ctx := context.Background()
	const org, scope = "org-a", "run-1"
	store := redisstate.NewAgentBudgetStore(client, prefix)
	scopes := agentbudget.NewScopes(store, time.Minute)
	toolCalls := redisstate.NewToolCallBudgetStore(client)
	guard := mcp.NewRunGuard(mcp.RunGuardConfig{States: scopes, Calls: toolCalls, KeyPrefix: prefix})
	path := "/-/orgs/" + org + "/runs/" + scope + "/"
	request := func(method, action, body string) *httptest.ResponseRecorder {
		return serve(s, method, path+action+"?org_id=wrong&run_id=wrong", body, adminGuardBearer)
	}
	call := func(id string) *mcp.CallContext {
		return &mcp.CallContext{
			ToolCallID: id, Agent: models.AgentContext{RunID: scope}, OrgConfig: s.TenantStore.Get(org),
			Principal: mcp.Principal{OrgID: org},
		}
	}
	assertUnblocked := func(cc *mcp.CallContext) {
		t.Helper()
		if denial := guard.Check(cc); denial != nil {
			t.Fatalf("tool call %s unexpectedly denied: %+v", cc.ToolCallID, denial)
		}
	}

	// An unset org envelope uses the same defaults as the live guard.
	assertAdminGuardState(t, request("GET", "guard", ""), `{"org_id":"org-a","run_id":"run-1","stopped":false,"stop_reason":"","calls":0,"max_calls":null,"on_breach":"stop","paused":false}`)
	if w := serve(s, "PUT", "/-/orgs/"+org+"/config", `{"routing":{"agents":{"envelopes":{"defaults":{"max_calls":1},"on_breach":"pause"}}}}`, adminGuardBearer); w.Code != http.StatusOK {
		t.Fatalf("set envelope = %d %s", w.Code, w.Body)
	}

	modelOptions := agentbudget.ScopeOptions{LimitMicros: 100}
	if _, refusal, err := scopes.Reserve(ctx, org, scope, "model-held", 3, modelOptions); err != nil || refusal != nil {
		t.Fatalf("set up model reservation: %+v (%v)", refusal, err)
	}
	toolBudgetKey := prefix + "mtb:{" + org + "}:" + scope + ":calls"
	if index, _, err := toolCalls.Reserve(ctx, "tool-held", []redisstate.ToolCallLimit{{Key: toolBudgetKey, Limit: 10}}, time.Minute); err != nil || index != -1 {
		t.Fatalf("set up independent tool limit: index %d (%v)", index, err)
	}

	prior := call("tc_before_reset")
	assertUnblocked(prior)
	if denial := guard.Check(call("tc_paused")); denial == nil || denial.Code != mcp.CodeRunPaused {
		t.Fatalf("tool call at max_calls = %+v; want agent_run_paused", denial)
	}
	assertAdminGuardState(t, request("GET", "guard", ""), `{"org_id":"org-a","run_id":"run-1","stopped":false,"stop_reason":"","calls":1,"max_calls":1,"on_breach":"pause","paused":true}`)

	const resumed = `{"org_id":"org-a","run_id":"run-1","stopped":false,"stop_reason":"","calls":0,"max_calls":1,"on_breach":"pause","paused":false}`
	assertAdminGuardState(t, request("POST", "resume", ""), resumed)
	assertAdminGuardState(t, request("POST", "resume", ""), resumed)

	// The pre-resume hold cannot be reopened or void a new allowance slot.
	if denial := guard.Check(call(prior.ToolCallID)); denial == nil || denial.Code != mcp.CodePolicyUnavailable {
		t.Fatalf("replayed hold after reset = %+v; want policy_unavailable", denial)
	}
	fresh := call("tc_after_reset")
	assertUnblocked(fresh)
	prior.Park().Complete()
	assertAdminGuardState(t, request("GET", "guard", ""), `{"org_id":"org-a","run_id":"run-1","stopped":false,"stop_reason":"","calls":1,"max_calls":1,"on_breach":"pause","paused":true}`)
	fresh.Executed = true
	fresh.Park().Complete()

	// Stopping overrides paused, preserves the count and gates model and tool calls.
	const stopped = `{"org_id":"org-a","run_id":"run-1","stopped":true,"stop_reason":"review.manual:1_A-Z","calls":1,"max_calls":1,"on_breach":"pause","paused":false}`
	assertAdminGuardState(t, request("POST", "stop", `{"reason":"review.manual:1_A-Z"}`), stopped)
	assertAdminGuardState(t, request("POST", "stop", `{"reason":"review.manual:1_A-Z"}`), stopped)
	assertAdminGuardState(t, request("GET", "guard", ""), stopped)
	assertAdminGuardState(t, serve(s, "GET", "/-/orgs/org-b/runs/run-1/guard", "", adminGuardBearer), `{"org_id":"org-b","run_id":"run-1","stopped":false,"stop_reason":"","calls":0,"max_calls":null,"on_breach":"stop","paused":false}`)
	if denial := guard.Check(call("tc_stopped")); denial == nil || denial.Code != agentbudget.CodeRunStopped {
		t.Fatalf("tool call after stop = %+v; want agent_run_stopped", denial)
	}
	if _, refusal, err := scopes.Reserve(ctx, org, scope, "model-before-resume", 1, agentbudget.ScopeOptions{LimitMicros: 100}); err != nil || refusal == nil || refusal.Code != agentbudget.CodeRunStopped || refusal.Status != http.StatusPaymentRequired {
		t.Fatalf("model reservation after stop = %+v (%v); want 402 agent_run_stopped", refusal, err)
	}

	assertAdminGuardState(t, request("POST", "stop", ""), `{"org_id":"org-a","run_id":"run-1","stopped":true,"stop_reason":"stopped_by_admin","calls":1,"max_calls":1,"on_breach":"pause","paused":false}`)
	assertAdminGuardState(t, request("POST", "resume", ""), resumed)
	if st, err := scopes.Peek(ctx, org, scope); err != nil || st.LimitMicros != 100 || st.HeldMicros != 3 {
		t.Fatalf("resume altered the model budget: %+v (%v)", st, err)
	}
	if n, err := client.Redis().Get(ctx, toolBudgetKey).Int64(); err != nil || n != 1 {
		t.Fatalf("resume altered the independent tool limit: %d (%v)", n, err)
	}
	resumedCall := call("tc_resumed")
	assertUnblocked(resumedCall)
	resumedCall.Park().Complete() // A fresh, undispatched hold still voids normally.
	assertAdminGuardState(t, request("GET", "guard", ""), resumed)
	if _, refusal, err := scopes.Reserve(ctx, org, scope, "model-after-resume", 1, agentbudget.ScopeOptions{LimitMicros: 100}); err != nil || refusal != nil {
		t.Fatalf("model reservation after resume = %+v (%v); want admission", refusal, err)
	}
}
