package providers

import (
	"bytes"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	urlLogPassword = "provider-url-password-4f4f4f4f4f4f"
	urlLogQueryKey = "provider-url-query-key-6e6e6e6e6e6e"
)

// captureProviderLogs routes slog to a buffer for the rest of the test.
func captureProviderLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &logs
}

// assertNoURLCredentials fails when text still holds the base_url's password
// or query key.
func assertNoURLCredentials(t *testing.T, where, text string) {
	t.Helper()
	masked := strings.NewReplacer(urlLogPassword, "<password>", urlLogQueryKey, "<query-key>").Replace(text)
	if strings.Contains(text, urlLogPassword) {
		t.Errorf("%s kept the base_url password: %s", where, masked)
	}
	if strings.Contains(text, urlLogQueryKey) {
		t.Errorf("%s kept the base_url query key: %s", where, masked)
	}
}

// closedServerAddr is the address of a server that is no longer listening.
func closedServerAddr(t *testing.T) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	addr := srv.Listener.Addr().String()
	srv.Close()
	return addr
}

// A refused base_url's error text, which the gateway logs, keeps the reason
// and leaves out a password or query key written into the URL.
func TestBaseURLErrorOmitsURLCredentials(t *testing.T) {
	userinfo := "org:" + urlLogPassword + "@"
	for _, tt := range []struct {
		name, baseURL string
		reason        BaseURLRejection
		want          string
	}{
		{"private address", "http://" + userinfo + "10.20.30.40:8080/v1?key=" + urlLogQueryKey, BaseURLPrivate, "10.20.30.40"},
		{"loopback address", "http://" + userinfo + "127.0.0.1:8080/v1?key=" + urlLogQueryKey, BaseURLLoopback, "loopback"},
		{"not http", "ftp://" + userinfo + "files.example.test/?key=" + urlLogQueryKey, BaseURLInvalid, "scheme must be http or https"},
		{"does not parse", "http://" + userinfo + "host.example.test/%zz?key=" + urlLogQueryKey, BaseURLInvalid, "invalid URL escape"},
		{"no scheme", "//" + userinfo + "files.example.test/?key=" + urlLogQueryKey, BaseURLInvalid, "scheme must be http or https"},
		{"no scheme separator", userinfo + "host.example.test:8080/v1?key=" + urlLogQueryKey, BaseURLInvalid, "scheme must be http or https"},
		{"password holding a slash", "http://org:" + urlLogPassword + "/rest@10.20.30.40:8080/v1?key=" + urlLogQueryKey, BaseURLInvalid, "does not parse"},
		{"password holding a question mark", "http://org:" + urlLogPassword + "?rest@10.20.30.40:8080/v1", BaseURLInvalid, "does not parse"},
		{"password holding a hash", "http://org:" + urlLogPassword + "#rest@10.20.30.40:8080/v1", BaseURLInvalid, "does not parse"},
		{"password holding a slash, no scheme", "//org:" + urlLogPassword + "/rest@10.20.30.40:8080/v1", BaseURLInvalid, "does not parse"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			err := validateBaseURL(tt.baseURL, false)
			var urlErr *BaseURLError
			if !errors.As(err, &urlErr) || urlErr.Reason != tt.reason {
				t.Fatalf("validateBaseURL reason = %v, want %d", err, tt.reason)
			}
			msg := err.Error()
			assertNoURLCredentials(t, "Error()", msg)
			if !strings.Contains(msg, tt.want) {
				t.Errorf("Error() lost its reason, want %q in it", tt.want)
			}
		})
	}

	// The build error wraps it, and is what the request path logs.
	_, err := NewOrgProviderCache(nil, false).GetOrCreateWithTenantConfig("org-1", "custom", "org-key", &tenant.ProviderConfig{
		APIKey:    "org-key",
		BaseURL:   "http://" + userinfo + "10.20.30.40:8080/v1?key=" + urlLogQueryKey,
		APIFormat: "openai",
		Enabled:   true,
	})
	if err == nil {
		t.Fatal("private base_url accepted without the opt-in")
	}
	assertNoURLCredentials(t, "the build error", err.Error())
}

// Building an org provider logs its base_url without the credentials written
// into it.
func TestOrgProviderLogOmitsURLCredentials(t *testing.T) {
	logs := captureProviderLogs(t)
	_, err := NewOrgProviderCache(nil, true).GetOrCreateWithTenantConfig("org-1", "custom", "org-key", &tenant.ProviderConfig{
		APIKey:    "org-key",
		BaseURL:   "http://org:" + urlLogPassword + "@10.20.30.40:8080/v1?key=" + urlLogQueryKey,
		APIFormat: "openai",
		Enabled:   true,
	})
	if err != nil {
		t.Fatalf("GetOrCreateWithTenantConfig: %v", err)
	}
	out := logs.String()
	if !strings.Contains(out, "created per-org provider") || !strings.Contains(out, "10.20.30.40") {
		t.Fatalf("the org provider build was not logged with its host: %s", out)
	}
	assertNoURLCredentials(t, "the org provider log", out)
}

// The startup log of a configured provider, and the model discovery and
// connectivity probes that fail against it, leave out the credentials in its
// base_url: from the logged URL and from the error, which quotes it again.
func TestProviderURLLogsOmitURLCredentials(t *testing.T) {
	base := "http://operator:" + urlLogPassword + "@" + closedServerAddr(t) + "/?key=" + urlLogQueryKey

	t.Run("provider registered", func(t *testing.T) {
		logs := captureProviderLogs(t)
		remote := false
		cfg := config.DefaultConfig()
		cfg.Providers = map[string]config.ProviderConfig{
			"custom": {APIFormat: "openai", BaseURL: base, APIKey: "operator-key", Models: []string{"m"}, Local: &remote},
		}
		if _, err := NewRegistry(cfg); err != nil {
			t.Fatalf("NewRegistry: %v", err)
		}
		out := logs.String()
		if !strings.Contains(out, "provider registered") {
			t.Fatalf("the provider was not logged: %s", out)
		}
		assertNoURLCredentials(t, "the provider registered log", out)
	})

	t.Run("auto-discover", func(t *testing.T) {
		logs := captureProviderLogs(t)
		if got := autoDiscoverModels("custom", &config.ProviderConfig{APIFormat: "openai", BaseURL: base}); got != nil {
			t.Fatalf("discovered %v from a closed server", got)
		}
		out := logs.String()
		if !strings.Contains(out, "auto-discover: failed to reach provider") {
			t.Fatalf("the failed discovery was not logged: %s", out)
		}
		assertNoURLCredentials(t, "the auto-discover log", out)
	})

	t.Run("connectivity check", func(t *testing.T) {
		logs := captureProviderLogs(t)
		connectivityCheck("custom", base, "", "")
		out := logs.String()
		if !strings.Contains(out, "connectivity check: provider unreachable") {
			t.Fatalf("the failed check was not logged: %s", out)
		}
		assertNoURLCredentials(t, "the connectivity check log", out)
	})
}
