package tenancy

import (
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// A token that an admin stored is no account of the person who calls. The answer
// says what is wrong with it and who can replace it, not "Connect your account".
func TestStoredCredentialIsNamedAsThat(t *testing.T) {
	const (
		place  = "in Connectors & MCP > Security & approvals > Credentials."
		remedy = "An Owner or Admin can replace it " + place
		stored = `{"enabled":true,"servers":{"github":{"url":"` + urlA + `","credential":{"mode":"shared","credential_id":"credential-one","state":"STATE","secret":{"type":"bearer","value":"synthetic"}}}}}`
	)
	down := errors.New("synthetic network fault")
	for name, tc := range map[string]struct {
		cfg    string
		answer error
		says   string // "" is no refusal for a credential
	}{
		"refused by the server": {strings.Replace(stored, "STATE", "active", 1), &mcp.HTTPStatusError{Status: 401}, "This server refused its stored credential. " + remedy},
		"forbidden":             {strings.Replace(stored, "STATE", "active", 1), &mcp.HTTPStatusError{Status: 403}, "The gateway could not connect to this server with its stored credential. " + remedy},
		"the server is down":    {strings.Replace(stored, "STATE", "active", 1), down, "The gateway has no connection to this server. The server may be down."},
		"the server fails":      {strings.Replace(stored, "STATE", "active", 1), &mcp.HTTPStatusError{Status: 500}, "The gateway has no connection to this server. The server may be down."},
		"expired":               {strings.Replace(stored, "STATE", "expired", 1), nil, "The stored credential of this server has expired. " + remedy},
		"revoked":               {strings.Replace(stored, "STATE", "revoked", 1), nil, "The stored credential of this server was changed or removed. " + remedy},
		"revoked, as the app sends it": {`{"enabled":true,"servers":{"github":{"url":"` + urlA + `","credential":{"mode":"shared","credential_id":"credential-one","state":"revoked"}}}}`, nil,
			"The stored credential of this server was changed or removed. " + remedy},
		"never stored": {`{"enabled":true,"servers":{"github":{"url":"` + urlA + `","credential":{"mode":"shared"}}}}`, nil,
			"This server has no stored credential. An Owner or Admin can add one " + place},
		"made for each call": {`{"enabled":true,"servers":{"github":{"url":"` + urlA + `","credential":{"mode":"exchange"}}}}`, down,
			"Connect your account for this server to use its tools."},
		"a person's own account": {`{"enabled":true,"servers":{"github":{"url":"` + urlA + `","credential":{"mode":"per_user"}}}}`, nil,
			"Connect your account for this server to use its tools."},
		"no credential": {`{"enabled":true,"servers":{"github":{"url":"` + urlA + `"}}}`, down, ""},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, Options{RetryInitial: time.Hour, RetryMax: time.Hour})
			r.factory.upstream(urlA, "search")
			if tc.answer != nil {
				d := *r.deps.Load()
				d.ClientFactory = func(mcp.ClientConfig) (mcp.UpstreamClient, error) { return nil, tc.answer }
				r.deps.Store(&d)
			}
			r.push("org-a", 1, tc.cfg)
			_, pool := r.resolve("org-a")
			if tc.answer != nil {
				eventually(t, "the failure is known", func() bool { s, _ := pool.Server("github"); return s.LastError != "" })
			}
			_, err := pool.Client("github", "", mcp.AuthOverride{})
			var d *mcp.Denial
			if tc.says == "" {
				if err == nil || errors.As(err, &d) {
					t.Fatalf("a server without a credential answered %v, want its own failure", err)
				}
				return
			}
			requireCredentialRefusal(t, err)
			if errors.As(err, &d); d.Message != tc.says {
				t.Errorf("message = %q\n   want = %q", d.Message, tc.says)
			}
			for _, unknown := range []string{mcp.StoredRefused, mcp.StoredForbidden, mcp.StoredMissing, mcp.StoredNotConnected} {
				if reason := d.Metadata.(map[string]any)["reason"]; reason == unknown {
					t.Errorf("reason = %v, which no client knows", reason)
				}
			}
			if shown := mcp.UpstreamFailure(err, urlA); shown != tc.says {
				t.Errorf("last_error = %q\n      want = %q", shown, tc.says)
			}
		})
	}
}

// A server that is switched off or removed while a session has it: its
// credential is as good as before.
func TestAServerThatIsSwitchedOffIsNamedAsThat(t *testing.T) {
	const credential = `"credential":{"mode":"shared","credential_id":"credential-one","state":"active","secret":{"type":"bearer","value":"synthetic"}}`
	for change, after := range map[string]string{
		"switched off": `"github":{"url":"` + urlA + `","enabled":false,` + credential + `}`,
		"removed":      ``,
	} {
		t.Run(change, func(t *testing.T) {
			r := newRig(t, Options{})
			u := r.factory.upstream(urlA, "search")
			r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`",`+credential+`}}}`)
			_, pool := r.resolve("org-a")
			c, err := pool.Client("github", "", mcp.AuthOverride{})
			if err != nil {
				t.Fatal(err)
			}
			r.push("org-a", 2, `{"enabled":true,"servers":{`+after+`}}`)
			err = credentialCall(c)
			requireCredentialRefusal(t, err)
			var d *mcp.Denial
			if errors.As(err, &d); d.Metadata.(map[string]any)["reason"] != "needs_reauth" || d.Message != "This server was switched off or removed." {
				t.Errorf("the answer is %+v", d)
			}
			if len(u.called()) != 0 {
				t.Error("the call reached the server")
			}
		})
	}
}
