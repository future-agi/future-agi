package mcp

import (
	"net/http"
	"strings"
	"testing"
)

// A call for an end user (X-Agentcc-End-User, admitted by the key's end_users
// permission) runs with that end user's credential through the real tools/call
// chain and the real callClient, never with the key owner's: the credential
// lookup that precedes the call, the client the pool is asked for and the
// refusal for an end user who has not connected all name the end user.

// endUserOrPersonTokens stands in for the credential resolver as the real one
// behaves: a call that acts for an end user is answered from that end user's
// token (or refused without a link), any other call from its person's.
type endUserOrPersonTokens struct{ persons, endUsers map[string]string }

func (r endUserOrPersonTokens) Resolve(cc *CallContext) (*AuthOverride, *Denial) {
	if cc.EndUser != "" {
		if tok, ok := r.endUsers[cc.EndUser]; ok {
			return &AuthOverride{Header: http.Header{"Authorization": {"Bearer " + tok}}}, nil
		}
		return nil, AuthRequiredEndUser(cc.Upstream.ServerID, AuthReasonNoToken)
	}
	if tok, ok := r.persons[cc.Principal.UserID]; ok {
		return &AuthOverride{Header: http.Header{"Authorization": {"Bearer " + tok}}}, nil
	}
	return nil, AuthRequired(cc.Upstream.ServerID, AuthReasonNoToken, "https://console.example/connect")
}

func endUserHeader(id string) map[string]string { return map[string]string{HeaderEndUser: id} }

var endUserResolver = endUserOrPersonTokens{
	persons:  map[string]string{"owner": "eu-test-token-owner"},
	endUsers: map[string]string{"cust_a": "eu-test-token-a", "cust_b": "eu-test-token-b"},
}

func callForEndUser(t *testing.T, f *w3bOrgFixture, endUser string) *Message {
	t.Helper()
	vf := &vsFixture{Server: f.Server, session: f.session}
	return vf.callResult(t, "", "issues__echo", endUserHeader(endUser))
}

func TestEndUserCallRunsWithTheEndUsersCredentialNotTheKeyOwners(t *testing.T) {
	for name, key := range map[string]Principal{
		"a key that names its owner": {Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "owner", EndUsers: true},
		"an organization key":        {Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", EndUsers: true},
	} {
		t.Run(name, func(t *testing.T) {
			f, pool, up := newCredentialFixture(t, endUserResolver)
			f.principal = key
			for _, id := range []string{"cust_a", "cust_b", "cust_a"} {
				if resp := callForEndUser(t, f, id); resp.Error != nil || denial(t, resp) != nil {
					t.Fatalf("%s: %+v %s", id, resp.Error, resp.Result)
				}
			}
			want := []string{"Bearer eu-test-token-a", "Bearer eu-test-token-b", "Bearer eu-test-token-a"}
			if got := upstreamAuthorizations(up); strings.Join(got, ",") != strings.Join(want, ",") {
				t.Fatalf("the upstream's calls carried %q, want %q", got, want)
			}
			for _, a := range pool.askedFor("issues") {
				owner := map[string]string{"eu-test-token-a": "eu:cust_a", "eu-test-token-b": "eu:cust_b"}[strings.TrimPrefix(a.authorization, "Bearer ")]
				if a.credKey != owner {
					t.Fatalf("the pool was asked for client %q with credential of %q, want the end user's own client", a.credKey, owner)
				}
			}
		})
	}
}

func TestEndUserWithoutAnAccountIsRefusedWithoutALinkAndNeverUsesTheKeyOwners(t *testing.T) {
	f, pool, up := newCredentialFixture(t, endUserResolver)
	f.principal = Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "owner", EndUsers: true}
	obj := requireDenialSchema(t, callForEndUser(t, f, "cust_unconnected"))
	meta, _ := obj["metadata"].(map[string]any)
	if obj["code"] != CodeAuthRequired || meta["connect_required"] != "end_user" {
		t.Fatalf("an end user with no account: %v, want auth_required with connect_required end_user", obj)
	}
	if _, link := meta["connect_url"]; link {
		t.Fatalf("an end user's refusal carries a link: %v", meta)
	}
	if got := upstreamAuthorizations(up); len(got) != 0 {
		t.Fatalf("the upstream was called %q for an end user who has not connected", got)
	}
	for _, a := range pool.askedFor("issues") {
		if strings.Contains(a.authorization, "owner") {
			t.Fatalf("the key owner's credential was used for an end user: %+v", a)
		}
	}
}

// Without the header the same key still acts as its person.
func TestKeyWithEndUsersStillActsAsItsPersonWithoutTheHeader(t *testing.T) {
	f, _, up := newCredentialFixture(t, endUserResolver)
	f.principal = Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "owner", EndUsers: true}
	if resp := f.call(t, "issues__echo"); resp.Error != nil || denial(t, resp) != nil {
		t.Fatalf("%+v %s", resp.Error, resp.Result)
	}
	if got := upstreamAuthorizations(up); len(got) != 1 || got[0] != "Bearer eu-test-token-owner" {
		t.Fatalf("the person's call carried %q", got)
	}
}
