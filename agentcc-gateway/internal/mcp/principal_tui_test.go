package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

type recordingVerifier struct {
	calls int
}

func (v *recordingVerifier) Verify(_ context.Context, token, _ string) (*Principal, error) {
	v.calls++
	if strings.HasPrefix(token, "eyJ") {
		return nil, errJWTRejected
	}
	return nil, nil
}

func TestResolveCallerAdmitsVerifiedBundleTUIAndNeverBypassesUntrustedJWT(t *testing.T) {
	s := NewServer(ServerConfig{VirtualServersEnabled: true})
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	s.SetIdentity(Identity{Keys: ks})
	v := &recordingVerifier{}
	deps := *s.Deps()
	deps.BearerVerifier = v
	s.SetDeps(deps)

	// 1. Verified BundleTUIPrincipal resolves cleanly with org + user + groups, EndUsers=false.
	exp := time.Now().Add(time.Hour)
	tuiKey := &auth.APIKey{
		ID:        "tui_org-a:usr-alice",
		Name:      "tui-session",
		Owner:     "usr-alice",
		Source:    "tui_jwt",
		Status:    "active",
		ExpiresAt: &exp,
		Metadata: map[string]string{
			"org_id":              "org-a",
			"user_id":             "usr-alice",
			"bundle_tier":         "tier_b",
			"bundle_auth_method":  "tui_jwt",
			"bundle_token_family": "fam-123",
			"bundle_groups":       "ws-eng,ws-core",
		},
	}
	req := httptest.NewRequest(http.MethodPost, "/mcp", nil)
	req.Header.Set("Authorization", "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c3ItYWxpY2UifQ.sig")
	req = req.WithContext(auth.WithBundleTUIPrincipal(req.Context(), tuiKey))

	caller, fail := s.resolveCaller(req)
	if fail != nil || caller == nil {
		t.Fatalf("verified BundleTUIPrincipal failed: fail=%+v", fail)
	}
	if caller.principal.Kind != PrincipalKey || caller.principal.OrgID != "org-a" ||
		caller.principal.UserID != "usr-alice" || caller.principal.KeyID != "tui_org-a:usr-alice" ||
		caller.principal.EndUsers || len(caller.principal.Groups) != 2 {
		t.Fatalf("unexpected TUI principal: %+v", caller.principal)
	}
	if v.calls != 0 {
		t.Fatalf("verified BundleTUIPrincipal should not invoke OAuth BearerVerifier, calls=%d", v.calls)
	}

	// 2. Untrusted JWT WITHOUT BundleTUIPrincipal MUST go through BearerVerifier and fail 401.
	untrustedReq := httptest.NewRequest(http.MethodPost, "/mcp", nil)
	untrustedReq.Header.Set("Authorization", "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJldmlsIn0.bad")
	if caller, fail := s.resolveCaller(untrustedReq); fail == nil || fail.code != AuthInvalidToken || caller != nil {
		t.Fatalf("untrusted JWT got caller=%+v fail=%+v, want invalid_token", caller, fail)
	}
	if v.calls != 1 {
		t.Fatalf("untrusted JWT MUST reach BearerVerifier, calls=%d", v.calls)
	}

	// 3. Defense-in-depth fail-closed checks on malformed/expired/inactive TUI principals.
	past := time.Now().Add(-time.Minute)
	badCases := map[string]*auth.APIKey{
		"expired":       {ID: "tui_org-a:u1", Source: "tui_jwt", Status: "active", ExpiresAt: &past, Metadata: map[string]string{"org_id": "org-a", "user_id": "u1", "bundle_auth_method": "tui_jwt", "bundle_tier": "tier_b"}},
		"revoked":       {ID: "tui_org-a:u1", Source: "tui_jwt", Status: "revoked", ExpiresAt: &exp, Metadata: map[string]string{"org_id": "org-a", "user_id": "u1", "bundle_auth_method": "tui_jwt", "bundle_tier": "tier_b"}},
		"wrong_source":  {ID: "tui_org-a:u1", Source: "config", Status: "active", ExpiresAt: &exp, Metadata: map[string]string{"org_id": "org-a", "user_id": "u1", "bundle_auth_method": "tui_jwt", "bundle_tier": "tier_b"}},
		"inactive_tier": {ID: "tui_org-a:u1", Source: "tui_jwt", Status: "active", ExpiresAt: &exp, Metadata: map[string]string{"org_id": "org-a", "user_id": "u1", "bundle_auth_method": "tui_jwt", "bundle_tier": "inactive"}},
		"missing_org":   {ID: "tui_:u1", Source: "tui_jwt", Status: "active", ExpiresAt: &exp, Metadata: map[string]string{"org_id": "", "user_id": "u1", "bundle_auth_method": "tui_jwt", "bundle_tier": "tier_b"}},
		"malformed_uid": {ID: "tui_org-a:u1:bad", Source: "tui_jwt", Status: "active", ExpiresAt: &exp, Metadata: map[string]string{"org_id": "org-a", "user_id": "u1:bad", "bundle_auth_method": "tui_jwt", "bundle_tier": "tier_b"}},
	}
	for name, badKey := range badCases {
		t.Run(name, func(t *testing.T) {
			r := httptest.NewRequest(http.MethodPost, "/mcp", nil)
			r = r.WithContext(auth.WithBundleTUIPrincipal(r.Context(), badKey))
			if c, f := s.resolveCaller(r); f == nil || c != nil {
				t.Fatalf("%s: expected refusal, got caller=%+v fail=%+v", name, c, f)
			}
		})
	}
}

func TestExecuteToolHTTPRespectsSchemaDryRunAndLiveExecution(t *testing.T) {
	var calls atomic.Int32
	schema := `{"type":"object","properties":{"repo":{"type":"string"}},"required":["repo"]}`
	up := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.tools = []json.RawMessage{
			json.RawMessage(`{"name":"get_repo","description":"Get repository info","inputSchema":` + schema + `}`),
		}
		f.onCall = func(req fakeRequest, _ func(any)) (any, *RPCError) {
			calls.Add(1)
			return map[string]any{"content": []map[string]string{{"type": "text", "text": "repo-ok"}}}, nil
		}
	})

	s := NewServer(ServerConfig{VirtualServersEnabled: false, Separator: "__"})
	client := NewClient(ClientConfig{ServerID: "gh", URL: up.URLPath()})
	if err := client.Connect(context.Background()); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	s.RegisterClient(client)

	r := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", nil)

	// 1. get_schema returns inputSchema without calling upstream.
	got, err := s.ExecuteToolHTTP(r, ExecuteToolRequest{Tool: "gh__get_repo", GetSchema: true})
	if err != nil || !got.OK || !strings.Contains(string(got.InputSchema), `"required":["repo"]`) || calls.Load() != 0 {
		t.Fatalf("get_schema got=%+v err=%v calls=%d", got, err, calls.Load())
	}

	// 2. dry_run catches missing required arg without calling upstream.
	got, err = s.ExecuteToolHTTP(r, ExecuteToolRequest{Tool: "gh__get_repo", Arguments: map[string]interface{}{}, DryRun: true})
	if err != nil || got.OK || got.Denial == nil || got.Denial.Code != "invalid_arguments" || calls.Load() != 0 {
		t.Fatalf("dry_run invalid args got=%+v err=%v calls=%d", got, err, calls.Load())
	}

	// 3. dry_run succeeds on valid args without calling upstream.
	got, err = s.ExecuteToolHTTP(r, ExecuteToolRequest{Tool: "gh__get_repo", Arguments: map[string]interface{}{"repo": "future-agi"}, DryRun: true})
	if err != nil || !got.OK || !got.Validated || calls.Load() != 0 {
		t.Fatalf("dry_run valid args got=%+v err=%v calls=%d", got, err, calls.Load())
	}

	// 4. live execution calls upstream once and returns result.
	got, err = s.ExecuteToolHTTP(r, ExecuteToolRequest{Tool: "gh__get_repo", Arguments: map[string]interface{}{"repo": "future-agi"}})
	if err != nil || !got.OK || !strings.Contains(string(got.Result), "repo-ok") || calls.Load() != 1 {
		t.Fatalf("live exec got=%+v err=%v calls=%d", got, err, calls.Load())
	}
}
