package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The admin-only answers below repeat an upstream error as it was recorded:
// GET /-/health/providers (the health monitor's last_error), the 422 of
// POST /-/admin/providers/{id}/rotate/promote (the validation call's error)
// and GET /-/mcp/status (an MCP server's last_error). An error from an HTTP
// call is a *url.Error carrying the whole URL it tried, so a base_url or MCP
// url written with a credential in it is published to whoever reads them.
// Every value marked SYNTH is a credential; the rest of the URL (host, path)
// and the error's own text are what the answer is for and must survive.

// adminRedactForm is one way a URL carries a credential.
type adminRedactForm struct {
	name string
	// url has a credential in it; keep is a part of it that is not secret.
	url, keep string
}

// adminRedactForms are the URL credential forms models.RedactCredentials
// removes, on a host that never resolves.
var adminRedactForms = []adminRedactForm{
	{"user and password", "https://svc:SYNTHPASS@provider.invalid/v1/models", "provider.invalid/v1/models"},
	{"user-only token", "https://SYNTHTOKEN@provider.invalid/v1/models", "provider.invalid/v1/models"},
	{"key in the query", "https://provider.invalid/v1/models?key=SYNTHKEY", "provider.invalid/v1/models"},
	{"sig beside a harmless param", "https://provider.invalid/v1/models?alt=sse&sig=SYNTHSIG", "alt=sse"},
	{"api_key in the query", "https://provider.invalid/v1/models?api_key=SYNTHAPIKEY", "provider.invalid/v1/models"},
	{"access_token in the query", "https://provider.invalid/v1/models?access_token=SYNTHACCESSTOKEN", "provider.invalid/v1/models"},
	{"a bad escape in the query", "https://provider.invalid/v1/models?key=SYNTHKEY%zz", "provider.invalid/v1/models"},
}

// assertNoSynth fails when the raw answer carries any SYNTH credential.
func assertNoSynth(t *testing.T, what, body string) {
	t.Helper()
	if strings.Contains(body, "SYNTH") {
		t.Errorf("%s carries a credential:\n%s", what, body)
	}
}

// providerHealthLastError is the last_error the health answer body gives
// providerID, under "providers".
func providerHealthLastError(t *testing.T, body []byte, providerID string) string {
	t.Helper()
	var answer struct {
		Providers []struct {
			ProviderID string `json:"id"`
			LastError  string `json:"last_error"`
		} `json:"providers"`
	}
	if err := json.Unmarshal(body, &answer); err != nil {
		t.Fatalf("health answer is not JSON: %v\n%s", err, body)
	}
	for _, p := range answer.Providers {
		if p.ProviderID == providerID {
			return p.LastError
		}
	}
	t.Fatalf("health answer lacks %s:\n%s", providerID, body)
	return ""
}

// TestAdminProviderHealthRedactsLastErrorURL: a provider call that failed in
// transport is recorded on the health monitor; GET /-/health/providers and
// GET /-/health/providers/{org_id} serve its last_error with the URL's
// credential removed, and the host, path and dial error kept.
func TestAdminProviderHealthRedactsLastErrorURL(t *testing.T) {
	for _, form := range adminRedactForms {
		t.Run(form.name, func(t *testing.T) {
			srv := r7RotServer(t, "http://127.0.0.1:9", 20*time.Millisecond, nil)
			// What http.Client.Do hands back for a call that got no answer.
			srv.handlers.healthMonitor.RecordError("openai", &url.Error{Op: "Post", URL: form.url,
				Err: errors.New("dial tcp: lookup provider.invalid: no such host")})

			for _, path := range []string{"/-/health/providers", "/-/health/providers/" + r7RotOrg} {
				w := r7RotDo(srv, http.MethodGet, path, "", r7RotAdmin)
				if w.Code != http.StatusOK {
					t.Fatalf("GET %s -> %d %s", path, w.Code, w.Body.String())
				}
				assertNoSynth(t, "GET "+path, w.Body.String())
				got := providerHealthLastError(t, w.Body.Bytes(), "openai")
				for _, keep := range []string{form.keep, "no such host"} {
					if !strings.Contains(got, keep) {
						t.Errorf("GET %s last_error lost %q, which is diagnostic, not secret: %q", path, keep, got)
					}
				}
			}
		})
	}
}

// TestAdminProviderHealthKeepsPlainLastError (control): an error with no
// credential in it is served as it was recorded.
func TestAdminProviderHealthKeepsPlainLastError(t *testing.T) {
	for _, msg := range []string{
		"provider error (HTTP 429): rate limit reached, retry in 30s",
		`Post "https://provider.invalid/v1/chat/completions": dial tcp: lookup provider.invalid: no such host`,
	} {
		srv := r7RotServer(t, "http://127.0.0.1:9", 20*time.Millisecond, nil)
		srv.handlers.healthMonitor.RecordError("openai", errors.New(msg))
		w := r7RotDo(srv, http.MethodGet, "/-/health/providers", "", r7RotAdmin)
		if w.Code != http.StatusOK {
			t.Fatalf("GET /-/health/providers -> %d %s", w.Code, w.Body.String())
		}
		if got := providerHealthLastError(t, w.Body.Bytes(), "openai"); got != msg {
			t.Errorf("last_error was rewritten:\n  recorded: %s\n  served:   %s", msg, got)
		}
	}
}

// promoteRotationError rotates provider "p" (base_url baseURL, openai
// format, so the validation call lists models) to a new key, promotes it and
// returns the 422 answer's raw body and its decoded error.
func promoteRotationError(t *testing.T, baseURL string) (string, string) {
	t.Helper()
	srv := r7RotServer(t, "http://127.0.0.1:9", 20*time.Millisecond, func(c *config.Config) {
		c.Providers["p"] = config.ProviderConfig{
			BaseURL: baseURL, APIKey: r7RotOld, APIFormat: "openai", Models: []string{"m-redact"},
			Rotation: config.RotationConfig{Enabled: true, DrainPeriod: 20 * time.Millisecond},
		}
	})
	if w := r7RotDo(srv, http.MethodPost, "/-/admin/providers/p/rotate", `{"new_key":"`+r7RotNew+`"}`, r7RotAdmin); w.Code != http.StatusOK {
		t.Fatalf("rotate -> %d %s", w.Code, w.Body.String())
	}
	w := r7RotDo(srv, http.MethodPost, "/-/admin/providers/p/rotate/promote", "", r7RotAdmin)
	body := w.Body.String()
	if w.Code != http.StatusUnprocessableEntity {
		t.Fatalf("promote -> %d %s; want 422", w.Code, body)
	}
	var answer struct {
		Error string `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil {
		t.Fatalf("promote answer is not JSON: %v\n%s", err, body)
	}
	if strings.Contains(body, r7RotNew[:8]) {
		t.Errorf("422 answer carries part of the new key: %s", body)
	}
	return body, answer.Error
}

// TestAdminRotatePromoteRedactsTransportErrorURL: a validation call to a
// base_url with a credential in it, where nothing listens, answers 422 saying
// it got no answer; the error names the host but never the credential.
func TestAdminRotatePromoteRedactsTransportErrorURL(t *testing.T) {
	closed := refusedAddr(t) // 127.0.0.1:<port>, nothing listening
	for _, tc := range []struct{ name, baseURL string }{
		{"user and password", "http://svc:SYNTHPASS@" + closed + "/v1"},
		{"user-only token", "http://SYNTHTOKEN@" + closed + "/v1"},
		{"key in the query", "http://" + closed + "/v1?key=SYNTHKEY"},
		{"sig in the query", "http://" + closed + "/v1?sig=SYNTHSIG"},
		{"api_key in the query", "http://" + closed + "/v1?api_key=SYNTHAPIKEY"},
		{"access_token in the query", "http://" + closed + "/v1?access_token=SYNTHACCESSTOKEN"},
		{"a bad escape in the query", "http://" + closed + "/v1?key=SYNTHKEY%zz"},
		{"all of them", "http://svc:SYNTHPASS@" + closed + "/v1?key=SYNTHKEY&sig=SYNTHSIG"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body, msg := promoteRotationError(t, tc.baseURL)
			assertNoSynth(t, "the promote answer", body)
			for _, keep := range []string{"got no answer from the provider", closed} {
				if !strings.Contains(msg, keep) {
					t.Errorf("the promote error lost %q, which is diagnostic, not secret: %q", keep, msg)
				}
			}
		})
	}
}

// TestAdminRotatePromoteKeepsPlainTransportError (control): with a base_url
// that carries no credential the error names the URL it tried as it was.
func TestAdminRotatePromoteKeepsPlainTransportError(t *testing.T) {
	closed := refusedAddr(t)
	_, msg := promoteRotationError(t, "http://"+closed+"/v1")
	want := `"http://` + closed + `/v1/models"`
	if !strings.Contains(msg, "got no answer from the provider") || !strings.Contains(msg, want) {
		t.Errorf("the promote error %q; want it to say it got no answer and name %s", msg, want)
	}
}

// mcpStatusLastError polls GET /-/mcp/status?org_id=org until server's
// last_error is set, and returns it with the raw body that carried it.
func mcpStatusLastError(t *testing.T, srv *Server, org, server string) (string, string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		w := serve(srv, "GET", "/-/mcp/status?org_id="+org, "", "Bearer mcp-admin")
		if w.Code != http.StatusOK {
			t.Fatalf("GET /-/mcp/status -> %d %s", w.Code, w.Body.String())
		}
		var status struct {
			Servers []struct {
				ServerID  string `json:"server_id"`
				LastError string `json:"last_error"`
			} `json:"servers"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &status); err != nil {
			t.Fatalf("status answer is not JSON: %v\n%s", err, w.Body.String())
		}
		for _, s := range status.Servers {
			if s.ServerID == server && s.LastError != "" {
				return w.Body.String(), s.LastError
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s never reported a last_error: %s", server, w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// TestAdminMCPStatusRedactsLastErrorURL: an org MCP server whose url carries
// a credential in its path or query fails to connect; GET /-/mcp/status serves
// its last_error with the scheme and host of the url only. (An org url with
// userinfo is refused at load, so only these forms reach here.)
func TestAdminMCPStatusRedactsLastErrorURL(t *testing.T) {
	for _, tc := range []struct{ name, url, keep string }{
		{"key in the query", "https://mcp.provider.invalid/sse?key=SYNTHKEY", "https://mcp.provider.invalid:"},
		{"sig beside a harmless param", "https://mcp.provider.invalid/sse?alt=sse&sig=SYNTHSIG", "https://mcp.provider.invalid:"},
		{"api_key in the query", "https://mcp.provider.invalid/mcp?api_key=SYNTHAPIKEY", "https://mcp.provider.invalid:"},
		{"access_token in the query", "https://mcp.provider.invalid/mcp?access_token=SYNTHACCESSTOKEN", "https://mcp.provider.invalid:"},
		{"a bad escape in the query", "https://mcp.provider.invalid/mcp?key=SYNTHKEY%zz", "https://mcp.provider.invalid:"},
		{"key in the path", "https://mcp.provider.invalid/api/mcp/s/SYNTHPATHKEY/mcp", "https://mcp.provider.invalid:"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// The fixture's client factory refuses every url it has no
			// upstream for with "connect <url>: connection refused".
			srv := newTenancyServer(t, nil)
			putOrg(t, srv, "org-redact", orgWithGithub(tc.url, ""))
			body, got := mcpStatusLastError(t, srv, "org-redact", "github")
			assertNoSynth(t, "GET /-/mcp/status", body)
			for _, keep := range []string{tc.keep, "connection refused"} {
				if !strings.Contains(got, keep) {
					t.Errorf("last_error lost %q, which is diagnostic, not secret: %q", keep, got)
				}
			}
		})
	}
}

// TestAdminMCPStatusKeepsPlainLastError (control): a url with no credential
// in it is named by its scheme and host too, and the rest of the error stays.
func TestAdminMCPStatusKeepsPlainLastError(t *testing.T) {
	srv := newTenancyServer(t, nil)
	putOrg(t, srv, "org-redact", orgWithGithub("https://mcp.provider.invalid/sse", ""))
	_, got := mcpStatusLastError(t, srv, "org-redact", "github")
	if want := "connect https://mcp.provider.invalid: connection refused"; !strings.Contains(got, want) {
		t.Errorf("last_error = %q; want it to carry %q unchanged", got, want)
	}
}
