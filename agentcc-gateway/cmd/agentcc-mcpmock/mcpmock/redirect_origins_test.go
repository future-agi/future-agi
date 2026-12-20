package mcpmock

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
)

// register posts client metadata with one redirect URI to the register URL and
// returns the status and the OAuth error code, if any.
func register(t *testing.T, registerURL, redirect string) (int, string) {
	t.Helper()
	body, _ := json.Marshal(map[string]any{
		"redirect_uris":              []string{redirect},
		"token_endpoint_auth_method": "none",
	})
	resp, err := http.Post(registerURL, "application/json", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	out := map[string]any{}
	_ = json.NewDecoder(resp.Body).Decode(&out)
	code, _ := out["error"].(string)
	return resp.StatusCode, code
}

func oauthMock(t *testing.T, origins []string) *httptest.Server {
	t.Helper()
	fix, err := LoadFixtures(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	m, err := New(Config{Auth: "oauth", PublicURL: "https://mock.example.test", RedirectOrigins: origins}, fix)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(m.Handler())
	t.Cleanup(srv.Close)
	return srv
}

// With redirect origins named, a client registers only redirect URIs on them,
// whatever their path, and the rule ignores letter case in the origin.
func TestRegistrationKeepsToTheNamedRedirectOrigins(t *testing.T) {
	srv := oauthMock(t, []string{"https://App.Example.test"})
	for _, tc := range []struct {
		redirect string
		status   int
	}{
		{"https://app.example.test/agentcc/mcp/connect/callback/", http.StatusCreated},
		{"https://APP.example.test/other/path", http.StatusCreated},
		{"https://evil.example.test/agentcc/mcp/connect/callback/", http.StatusBadRequest},
		{"https://app.example.test:8443/cb", http.StatusBadRequest},
		{"http://localhost:9000/cb", http.StatusBadRequest},
	} {
		status, code := register(t, srv.URL+"/register", tc.redirect)
		if status != tc.status {
			t.Errorf("register %s = %d (%s), want %d", tc.redirect, status, code, tc.status)
		}
		if tc.status == http.StatusBadRequest && code != "invalid_redirect_uri" {
			t.Errorf("register %s: error %q, want invalid_redirect_uri", tc.redirect, code)
		}
	}
}

// Without redirect origins the e2e mock keeps OAuth 2.1's rule alone: any
// https redirect, or http on loopback.
func TestRegistrationWithoutRedirectOriginsKeepsTheOAuthRule(t *testing.T) {
	srv := oauthMock(t, nil)
	for _, redirect := range []string{"https://anywhere.example.test/cb", "http://127.0.0.1:9000/cb"} {
		if status, code := register(t, srv.URL+"/register", redirect); status != http.StatusCreated {
			t.Errorf("register %s = %d (%s), want 201", redirect, status, code)
		}
	}
}

// A redirect origin is scheme://host[:port] and nothing else.
func TestARedirectOriginWithAPathOrNoSchemeIsRefused(t *testing.T) {
	fix, err := LoadFixtures(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"https://app.example.test/cb", "app.example.test", "ftp://app.example.test", "https://app.example.test?x=1", ""} {
		if _, err := New(Config{Auth: "oauth", PublicURL: "https://mock.example.test", RedirectOrigins: []string{bad}}, fix); err == nil {
			t.Errorf("redirect origin %q accepted, want an error", bad)
		}
	}
}

// Staging mode limits redirects to its own public origin by default, so on a
// shared staging host the mock is no open redirector; MCPMOCK_REDIRECT_ORIGINS
// names others, such as the API host where the product's callback lives.
func TestStagingLimitsRedirectsToItsOrigins(t *testing.T) {
	env := func(kv map[string]string) func(string) (string, bool) {
		return func(k string) (string, bool) { v, ok := kv[k]; return v, ok }
	}
	cfg, _, on, err := StagingEnv(env(map[string]string{EnvStagingPublicBase: stagingBase}))
	if err != nil || !on {
		t.Fatalf("StagingEnv: on=%v err=%v", on, err)
	}
	if want := []string{"https://staging.example.test"}; !reflect.DeepEqual(cfg.RedirectOrigins, want) {
		t.Errorf("default redirect origins = %v, want %v", cfg.RedirectOrigins, want)
	}
	cfg, _, _, err = StagingEnv(env(map[string]string{
		EnvStagingPublicBase:      stagingBase,
		EnvStagingRedirectOrigins: " https://api.example.test , https://Staging.example.test ",
	}))
	if err != nil {
		t.Fatal(err)
	}
	if want := []string{"https://api.example.test", "https://staging.example.test"}; !reflect.DeepEqual(cfg.RedirectOrigins, want) {
		t.Errorf("named redirect origins = %v, want %v", cfg.RedirectOrigins, want)
	}
	if _, _, _, err := StagingEnv(env(map[string]string{EnvStagingPublicBase: stagingBase, EnvStagingRedirectOrigins: "https://api.example.test/cb"})); err == nil {
		t.Error("a redirect origin with a path was accepted, want an error")
	}

	srv := stagingServer(t)
	if status, code := register(t, srv.URL+stagingPath+"/register", "https://evil.example.test/cb"); status != http.StatusBadRequest || code != "invalid_redirect_uri" {
		t.Errorf("staging register on another origin = %d (%s), want 400 invalid_redirect_uri", status, code)
	}
	if status, code := register(t, srv.URL+stagingPath+"/register", "https://staging.example.test/agentcc/mcp/connect/callback/"); status != http.StatusCreated {
		t.Errorf("staging register on its own origin = %d (%s), want 201", status, code)
	}
}
