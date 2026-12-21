package mcp

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// X-Agentcc-End-User names the organization's end user a call acts for. Only a
// key with the end_users permission may send it; from any other caller it is
// refused, never ignored.

func endUserCall(t *testing.T, p Principal, header string) *CallContext {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/mcp", nil)
	if header != "" {
		r.Header.Set(HeaderEndUser, header)
	}
	s := NewServer(ServerConfig{})
	cc := s.newCallContext(r, &Message{Method: MethodToolsCall}, nil)
	cc.Principal = p
	if d := parseAgent(s, cc); d != nil {
		t.Fatalf("parseAgent: %v", d)
	}
	return cc
}

func TestEndUserHeaderWithoutThePermissionIsRefused(t *testing.T) {
	s := NewServer(ServerConfig{})
	for name, p := range map[string]Principal{
		"org key without the permission": {Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a"},
		"personal key":                   {Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "u1"},
		"oauth member":                   {Kind: PrincipalOAuth, OrgID: "org-a", UserID: "u1"},
		"runtime token":                  {Kind: PrincipalRuntime, OrgID: "org-a"},
	} {
		cc := endUserCall(t, p, "cust_42")
		d := resolveEndUser(s, cc)
		if d == nil || d.Code != CodeEndUserIdentityRequired {
			t.Errorf("%s: %v, want a refusal %s", name, d, CodeEndUserIdentityRequired)
		}
		if cc.EndUser != "" {
			t.Errorf("%s: the header was honoured: %q", name, cc.EndUser)
		}
	}
}

func TestEndUserHeaderWithThePermissionActsForThatEndUser(t *testing.T) {
	s := NewServer(ServerConfig{})
	cc := endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", EndUsers: true}, "cust_42")
	if d := resolveEndUser(s, cc); d != nil {
		t.Fatalf("a permitted key was refused: %v", d)
	}
	if cc.EndUser != "cust_42" {
		t.Fatalf("EndUser = %q, want cust_42", cc.EndUser)
	}
}

func TestEndUserHeaderMustHaveTheEndUserShape(t *testing.T) {
	s := NewServer(ServerConfig{})
	for _, bad := range []string{"has space", "a/b", "fau_member", "#shared", string(make([]byte, 129))} {
		cc := endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", EndUsers: true}, bad)
		if d := resolveEndUser(s, cc); d == nil || d.Code != CodeEndUserIdentityRequired {
			t.Errorf("%q: %v, want a refusal", bad, d)
		}
	}
}

func TestEndUserHeaderIsNeverForwardedUpstream(t *testing.T) {
	cc := endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", EndUsers: true}, "cust_42")
	if v := cc.Request().Header.Get(HeaderEndUser); v != "" {
		t.Fatalf("the header survived hook 2: %q", v)
	}
}

func TestNoHeaderNoEndUser(t *testing.T) {
	s := NewServer(ServerConfig{})
	cc := endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", EndUsers: true}, "")
	if d := resolveEndUser(s, cc); d != nil || cc.EndUser != "" {
		t.Fatalf("no header: %v, %q", d, cc.EndUser)
	}
}
