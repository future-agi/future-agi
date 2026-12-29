package mcp

import (
	"net/http"
	"testing"
)

// The end-user admission (step 12a) judges X-Agentcc-End-User on every chain
// that resolves a credential, not only on tools/call: a header the key may not
// send is refused, and an admitted one is the principal the credential step
// acts for. Without it the header would be ignored and the key's own person
// credential used for what the caller meant as an end user.

var credentialChains = map[string][]chainStep{
	"tools/call":     toolsCallChain,
	"resources/read": resourcesReadChain,
	"prompts/get":    promptsGetChain,
}

// admission is the chain's end-user admission: the full step on tools/call, the
// header judgement alone where no vendor identity is resolved.
func stepIndex(chain []chainStep, name string) int {
	for i, step := range chain {
		if step.name == name || (name == hookResolveEndUser && step.name == hookAdmitEndUser) {
			return i
		}
	}
	return -1
}

func TestEveryCredentialChainAdmitsTheEndUserBeforeTheCredential(t *testing.T) {
	for name, chain := range credentialChains {
		admit, credential := stepIndex(chain, hookResolveEndUser), stepIndex(chain, hookResolveCredential)
		if credential < 0 {
			t.Fatalf("%s: the chain has no credential step", name)
		}
		if admit < 0 || admit > credential {
			t.Errorf("%s: end-user admission at %d, credential at %d, want admission first", name, admit, credential)
		}
	}
}

func TestEndUserHeaderIsJudgedOnEveryCredentialChain(t *testing.T) {
	s := NewServer(ServerConfig{})
	for name, chain := range credentialChains {
		i := stepIndex(chain, hookResolveEndUser)
		if i < 0 {
			t.Errorf("%s: no end-user admission step", name)
			continue
		}
		run := chain[i].run

		cc := endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "u1"}, "cust_42")
		if d := run(s, cc); d == nil || d.Code != CodeEndUserIdentityRequired || d.HTTPStatus != http.StatusForbidden {
			t.Errorf("%s: a key without end_users: %v, want 403 %s", name, d, CodeEndUserIdentityRequired)
		}

		cc = endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "u1", EndUsers: true}, "cust_42")
		if d := run(s, cc); d != nil || cc.EndUser != "cust_42" {
			t.Errorf("%s: a key with end_users: %v, EndUser %q, want cust_42", name, d, cc.EndUser)
		}

		cc = endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", EndUsers: true}, "has space")
		if d := run(s, cc); d == nil || d.HTTPStatus != http.StatusBadRequest {
			t.Errorf("%s: a malformed header: %v, want 400", name, d)
		}
	}
}

// endUserSeen is a CredentialResolver that records the end user and the
// person identity the credential step handed it.
type endUserSeen struct {
	endUser, user string
	calls         int
}

func (r *endUserSeen) Resolve(cc *CallContext) (*AuthOverride, *Denial) {
	r.calls++
	r.endUser, r.user = cc.EndUser, cc.Principal.UserID
	return nil, nil
}

// An admitted X-Agentcc-End-User reaches the credential resolver as the call's
// end user on resources/read and prompts/get, through the chain's own admission
// and credential steps, so the resolver answers for the end user and not for
// the key's person.
func TestAdmittedEndUserReachesTheCredentialResolverOnEveryChain(t *testing.T) {
	for _, name := range []string{"resources/read", "prompts/get"} {
		s := NewServer(ServerConfig{})
		seen := &endUserSeen{}
		s.SetDeps(Deps{CredentialResolver: seen})
		chain := credentialChains[name]
		cc := endUserCall(t, Principal{Kind: PrincipalKey, KeyID: "k1", OrgID: "org-a", UserID: "u1", EndUsers: true}, "cust_42")
		if d := chain[stepIndex(chain, hookResolveEndUser)].run(s, cc); d != nil {
			t.Fatalf("%s: admission refused: %v", name, d)
		}
		if d := chain[stepIndex(chain, hookResolveCredential)].run(s, cc); d != nil {
			t.Fatalf("%s: credential step refused: %v", name, d)
		}
		if seen.calls != 1 || seen.endUser != "cust_42" {
			t.Errorf("%s: resolver saw end user %q in %d calls, want cust_42 once", name, seen.endUser, seen.calls)
		}
	}
}
