package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

type assistantsACLRecorder struct {
	mu       sync.Mutex
	requests []string
	bodies   []string
	models   map[string]string
}

func newAssistantsACLUpstream(t *testing.T, assistantModels map[string]string) (*httptest.Server, *assistantsACLRecorder) {
	t.Helper()
	rec := &assistantsACLRecorder{models: assistantModels}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		rec.mu.Lock()
		rec.requests = append(rec.requests, r.Method+" "+r.URL.Path)
		if r.Method == http.MethodPost {
			rec.bodies = append(rec.bodies, string(raw))
		}
		rec.mu.Unlock()

		if r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/v1/assistants/") {
			id := strings.TrimPrefix(r.URL.Path, "/v1/assistants/")
			if m, ok := rec.models[id]; ok {
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, `{"id":"`+id+`","object":"assistant","model":"`+m+`"}`)
				return
			}
			w.WriteHeader(http.StatusNotFound)
			io.WriteString(w, `{"error":{"message":"No assistant found"}}`)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"id":"ok_1","status":"queued","model":"gpt-4o-mini"}`)
	}))
	t.Cleanup(ts.Close)
	return ts, rec
}

func (r *assistantsACLRecorder) count(prefix string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	n := 0
	for _, req := range r.requests {
		if strings.HasPrefix(req, prefix) {
			n++
		}
	}
	return n
}

func (r *assistantsACLRecorder) lastBody() string {
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.bodies) == 0 {
		return ""
	}
	return r.bodies[len(r.bodies)-1]
}

func newAssistantsACLGateway(t *testing.T, upstreamURL string, keys []config.AuthKeyConfig, groups config.AccessGroupsConfig, rbacCfg *config.RBACConfig) string {
	t.Helper()
	ks := auth.NewKeyStore(config.AuthConfig{Keys: keys})
	plugins := []pipeline.Plugin{authplugin.New(ks, true)}
	if rbacCfg != nil {
		plugins = append(plugins, rbacplugin.New(rbacpkg.NewStore(*rbacCfg), true))
	}
	srv := streamingServer(t, upstreamURL, plugins...)
	srv.keyStore = ks
	srv.handlers.keyStore = ks
	if len(groups) > 0 {
		srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(groups)
	}
	ts := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(ts.Close)
	return ts.URL
}

func assistantsCall(t *testing.T, gateway, method, path, key, body string, headers map[string]string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(method, gateway+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	out, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading the response: %v", err)
	}
	return resp.StatusCode, string(out)
}

func TestCreateAssistant_RefusesDisallowedKeyModel(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "restricted", Key: "sk-restricted", Models: []string{"gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/assistants", "sk-restricted", `{"model":"gpt-4o","name":"blocked"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateAssistant status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/assistants") != 0 {
		t.Fatalf("upstream POST /v1/assistants was called despite disallowed model")
	}
}

func TestCreateAssistant_RefusesDisallowedAccessGroupModel(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "grouped", Key: "sk-grouped", Metadata: map[string]string{"access_groups": "tier-mini"}},
	}, config.AccessGroupsConfig{
		"tier-mini": {Models: []string{"gpt-4o-mini"}},
	}, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/assistants", "sk-grouped", `{"model":"gpt-4o","name":"blocked"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateAssistant access-group status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/assistants") != 0 {
		t.Fatalf("upstream POST /v1/assistants was called despite access group refusal")
	}
}

func TestCreateAssistant_RefusesDisallowedRBACModel(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	rbacCfg := &config.RBACConfig{
		Enabled:     true,
		DefaultRole: "mini-only",
		Roles: map[string]config.RBACRoleConfig{
			"mini-only": {Permissions: []string{"providers:openai", "models:gpt-4o-mini"}},
		},
	}
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "rbac-user", Key: "sk-rbac"},
	}, nil, rbacCfg)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/assistants", "sk-rbac", `{"model":"gpt-4o","name":"blocked"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateAssistant RBAC status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/assistants") != 0 {
		t.Fatalf("upstream POST /v1/assistants was called despite RBAC refusal")
	}
}

func TestCreateAssistant_AllowsPermittedModelAndStripsPrefix(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "prefixed", Key: "sk-prefixed", Models: []string{"openai/gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/assistants", "sk-prefixed", `{"model":"openai/gpt-4o-mini","name":"ok"}`, nil)
	if status != http.StatusOK {
		t.Fatalf("CreateAssistant allowed status = %d, want 200; body=%s", status, body)
	}
	if !strings.Contains(rec.lastBody(), `"model":"gpt-4o-mini"`) {
		t.Fatalf("expected stripped model gpt-4o-mini in upstream body, got %s", rec.lastBody())
	}
}

func TestUpdateAssistant_RefusesDisallowedKeyModel(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "restricted", Key: "sk-restricted", Models: []string{"gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/assistants/asst_1", "sk-restricted", `{"model":"gpt-4o"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("UpdateAssistant status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/assistants/asst_1") != 0 {
		t.Fatalf("upstream POST /v1/assistants/asst_1 was called despite disallowed model")
	}
}

func TestCreateRun_InheritedAssistantModelRefusedByKey(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, map[string]string{
		"asst_big":  "gpt-4o",
		"asst_mini": "gpt-4o-mini",
	})
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "restricted", Key: "sk-restricted", Models: []string{"gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-restricted", `{"assistant_id":"asst_big"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateRun inherited disallowed model status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/thread_1/runs") != 0 {
		t.Fatalf("upstream POST /runs was called despite disallowed assistant model")
	}

	status, body = assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-restricted", `{"assistant_id":"asst_mini"}`, nil)
	if status != http.StatusOK {
		t.Fatalf("CreateRun inherited allowed model status = %d, want 200; body=%s", status, body)
	}
}

func TestCreateRun_InheritedAssistantModelRefusedByRBAC(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, map[string]string{
		"asst_big": "gpt-4o",
	})
	rbacCfg := &config.RBACConfig{
		Enabled:     true,
		DefaultRole: "mini-only",
		Roles: map[string]config.RBACRoleConfig{
			"mini-only": {Permissions: []string{"providers:openai", "models:gpt-4o-mini"}},
		},
	}
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "rbac-user", Key: "sk-rbac"},
	}, nil, rbacCfg)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-rbac", `{"assistant_id":"asst_big"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateRun RBAC inherited model status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/thread_1/runs") != 0 {
		t.Fatalf("upstream POST /runs was called despite RBAC refusal on assistant model")
	}
}

func TestCreateRun_ExplicitModelRefusedByAccessGroup(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "grouped", Key: "sk-grouped", Metadata: map[string]string{"access_groups": "tier-mini"}},
	}, config.AccessGroupsConfig{
		"tier-mini": {Models: []string{"gpt-4o-mini"}},
	}, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-grouped", `{"assistant_id":"asst_1","model":"gpt-4o"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateRun access-group status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/thread_1/runs") != 0 {
		t.Fatalf("upstream POST /runs was called despite access group refusal")
	}
}

func TestCreateThreadAndRun_InheritedAssistantModelRefused(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, map[string]string{
		"asst_big": "gpt-4o",
	})
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "restricted", Key: "sk-restricted", Models: []string{"gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/runs", "sk-restricted", `{"assistant_id":"asst_big"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateThreadAndRun inherited disallowed model status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/runs") != 0 {
		t.Fatalf("upstream POST /v1/threads/runs was called despite disallowed assistant model")
	}
}

func TestCreateRun_RejectsInvalidAssistantIDTraversal(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, nil)
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "restricted", Key: "sk-restricted", Models: []string{"gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-restricted", `{"assistant_id":"../other"}`, nil)
	if status != http.StatusBadRequest {
		t.Fatalf("CreateRun invalid assistant_id status = %d, want 400; body=%s", status, body)
	}
	if rec.count("GET /v1/assistants") != 0 || rec.count("POST ") != 0 {
		t.Fatalf("upstream should not be called for invalid assistant_id")
	}
}

func TestCreateRun_InheritedAssistantModelMissingModelFailsClosed(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, map[string]string{
		"asst_empty": "",
	})
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "restricted", Key: "sk-restricted", Models: []string{"gpt-4o-mini"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-restricted", `{"assistant_id":"asst_empty"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateRun missing assistant model status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/thread_1/runs") != 0 {
		t.Fatalf("upstream POST /runs should not be called when assistant model is missing")
	}
}

func TestCreateRun_InheritedAssistantModelMatchesPrefixedKeyModel(t *testing.T) {
	up, rec := newAssistantsACLUpstream(t, map[string]string{
		"asst_mini": "gpt-4o-mini",
	})
	gw := newAssistantsACLGateway(t, up.URL, []config.AuthKeyConfig{
		{KeyType: "internal", Name: "prefixed", Key: "sk-prefixed", Models: []string{"openai/gpt-4o-mini"}},
		{KeyType: "internal", Name: "other", Key: "sk-other", Models: []string{"openai/gpt-4o"}},
	}, nil, nil)

	status, body := assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-prefixed", `{"assistant_id":"asst_mini"}`, nil)
	if status != http.StatusOK {
		t.Fatalf("CreateRun inherited model with prefixed key status = %d, want 200; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/thread_1/runs") != 1 {
		t.Fatalf("upstream POST /runs calls = %d, want 1", rec.count("POST /v1/threads/thread_1/runs"))
	}
	if strings.Contains(rec.lastBody(), `"model"`) {
		t.Fatalf("run body should not gain a model field, got %s", rec.lastBody())
	}

	status, body = assistantsCall(t, gw, http.MethodPost, "/v1/threads/thread_1/runs", "sk-other", `{"assistant_id":"asst_mini"}`, nil)
	if status != http.StatusForbidden {
		t.Fatalf("CreateRun inherited model with key lacking it status = %d, want 403; body=%s", status, body)
	}
	if rec.count("POST /v1/threads/thread_1/runs") != 1 {
		t.Fatalf("upstream POST /runs was called despite key lacking the assistant model")
	}
}
