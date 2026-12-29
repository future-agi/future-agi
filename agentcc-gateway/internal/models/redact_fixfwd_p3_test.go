package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// Class (iii): more removed credentials than the echo pass used to look for.
// Go's echo of each one (lookup TOKEN) still goes, whichever URL it was in.
func TestRedactFixFwd_EchoPassPastEightSecrets(t *testing.T) {
	for _, n := range []int{9, 12, 40} {
		t.Run(fmt.Sprint(n), func(t *testing.T) {
			var urls, echoes []string
			for i := 1; i <= n; i++ {
				urls = append(urls, fmt.Sprintf("https://SYNTHECHO%03d@h%d.invalid/", i, i))
				echoes = append(echoes, fmt.Sprintf("lookup SYNTHECHO%03d: no such host", i))
			}
			in := strings.Join(urls, " ") + "; " + strings.Join(echoes, "; ")
			got := RedactCredentials(in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
			var wantU, wantE []string
			for i := 1; i <= n; i++ {
				wantU = append(wantU, fmt.Sprintf("https://REDACTED@h%d.invalid/", i))
				wantE = append(wantE, "lookup REDACTED: no such host")
			}
			if want := strings.Join(wantU, " ") + "; " + strings.Join(wantE, "; "); got != want {
				t.Errorf("got  %q\nwant %q", got, want)
			}
		})
	}
}

// Class (iv): a scheme-relative URL whose userinfo holds a "/" or a "#" is a
// URL with a userinfo, as one with a scheme is.
func TestRedactFixFwd_SchemeRelativeSlashOrHashInUserinfo(t *testing.T) {
	for _, tt := range []struct{ name, in, want string }{
		{"token with a slash", `see //SYNTHSR01/x@h.invalid/x`, `see //REDACTED@h.invalid/x`},
		{"token with a hash", `see //SYNTHSR02#x@h.invalid/x`, `see //REDACTED@h.invalid/x`},
		{"password with a slash", `see //u:SYNTHSR03/x@h.invalid/x`, `see //u:REDACTED@h.invalid/x`},
		{"token with a slash, Go echo", `Get "//SYNTHSR04/x@h.invalid/v1": lookup SYNTHSR04: no such host`,
			`Get "//REDACTED@h.invalid/v1": lookup REDACTED: no such host`},
		{"nested in a query", `https://h.invalid/cb?next=//SYNTHSR05/x@h.invalid/`, `https://h.invalid/cb?next=//REDACTED@h.invalid/`},
		{"nested with a hash", `https://h.invalid/cb?next=//SYNTHSR06%23x@h.invalid/`, ``},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
			if tt.want != "" && got != tt.want {
				t.Errorf("got  %q\nwant %q", got, tt.want)
			}
		})
	}
	for _, in := range []string{
		`see //h.invalid/x and //cdn.invalid/@scope/pkg`,
		`a comment // with an @mention in it`,
		`see //h.invalid/a/b@c`,
	} {
		if got := RedactCredentials(in); got != in {
			t.Errorf("changed text with no credential:\n in  %q\n got %q", in, got)
		}
	}
}

// Class (v): a password of digits then a "/" on a host with no ".".
func TestRedactFixFwd_DigitPasswordSlashDotlessHost(t *testing.T) {
	for _, tt := range []struct{ name, in, want string }{
		{"path after", `Post "https://user:1234/SYNTHDP01@host/v1": dial tcp: lookup user`, `Post "https://user:REDACTED@host/v1": dial tcp: lookup user`},
		{"no path", `https://user:1234/SYNTHDP02@host`, `https://user:REDACTED@host`},
		{"host with a port", `https://svc:99/SYNTHDP03@backend:8443/v1`, `https://svc:REDACTED@backend:8443/v1`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
			if got != tt.want {
				t.Errorf("got  %q\nwant %q", got, tt.want)
			}
		})
	}
	for _, in := range []string{
		`https://registry:4873/@types/node`,
		`https://localhost:8080/x@host`,
		`https://svc:8080/a/b@c`,
		`https://svc:8080/x`,
	} {
		if got := RedactCredentials(in); got != in {
			t.Errorf("changed text with no credential:\n in  %q\n got %q", in, got)
		}
	}
}

// Class (vii): an error's param reaches the client next to its metadata,
// and a URL credential in it goes as it does there.
func TestRedactFixFwd_WriteErrorParam(t *testing.T) {
	for _, tt := range []struct{ name, param, want string }{
		{"query key", "https://h.invalid/v1/x?key=SYNTHPRM01", "https://h.invalid/v1/x?key=REDACTED"},
		{"userinfo", "https://u:SYNTHPRM02@h.invalid/", "https://u:REDACTED@h.invalid/"},
		{"control", "messages[0].content", "messages[0].content"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			p := tt.param
			w := httptest.NewRecorder()
			WriteError(w, &APIError{Status: http.StatusBadRequest, Type: "invalid_request_error", Code: "invalid_value", Message: "bad", Param: &p})
			if w.Code != http.StatusBadRequest {
				t.Fatalf("status %d", w.Code)
			}
			if strings.Contains(w.Body.String(), "SYNTH") {
				t.Errorf("a credential reached the client: %s", w.Body.String())
			}
			var env ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil {
				t.Fatal(err)
			}
			if env.Error.Param == nil || *env.Error.Param != tt.want {
				t.Errorf("param %v, want %q", env.Error.Param, tt.want)
			}
			if env.Error.Type != "invalid_request_error" || env.Error.Code != "invalid_value" || env.Error.Message != "bad" {
				t.Errorf("other fields changed: %+v", env.Error)
			}
			if p != tt.param {
				t.Errorf("the caller's param was modified: %q", p)
			}
		})
	}
}
