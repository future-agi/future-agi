package providers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Pieces of a base_url's userinfo written without percent-encoding. Each is
// long and appears nowhere else.
const (
	baseURLUserinfoFirst  = "providerFirstQ7m2x9k4"
	baseURLUserinfoSecond = "providerSecondR8n3y1j5"
	baseURLUserinfoDigits = "739182645075"
)

// baseURLWithUserinfo is a base_url whose userinfo has no clean split from the
// rest of it, and the pieces of that userinfo.
type baseURLWithUserinfo struct {
	name      string
	url       string
	fragments []string
}

func baseURLsWithAmbiguousUserinfo() []baseURLWithUserinfo {
	host := "@provider-host.example.test/v1"
	both := []string{baseURLUserinfoFirst, baseURLUserinfoSecond}
	digits := []string{baseURLUserinfoDigits, baseURLUserinfoSecond}
	return []baseURLWithUserinfo{
		{"a space in the password", "http://vecuser:" + baseURLUserinfoFirst + " " + baseURLUserinfoSecond + host, both},
		{"a slash in the password", "http://vecuser:" + baseURLUserinfoFirst + "/" + baseURLUserinfoSecond + host, both},
		{"a question mark in the user", "http://" + baseURLUserinfoFirst + "?" + baseURLUserinfoSecond + host, both},
		{"digits and a hash", "http://vecuser:" + baseURLUserinfoDigits + "#" + baseURLUserinfoSecond + host, digits},
		{"digits and a slash", "http://vecuser:" + baseURLUserinfoDigits + "/" + baseURLUserinfoSecond + host, digits},
		{"digits and a question mark", "http://vecuser:" + baseURLUserinfoDigits + "?" + baseURLUserinfoSecond + host, digits},
		{"two at signs", "http://vecuser:" + baseURLUserinfoFirst + "@" + baseURLUserinfoSecond + "/rest" + host, both},
	}
}

// assertNoBaseURLUserinfo fails when text holds any of fragments.
func assertNoBaseURLUserinfo(t *testing.T, where, text string, fragments []string) {
	t.Helper()
	for _, fragment := range fragments {
		if strings.Contains(text, fragment) {
			t.Errorf("%s kept part of the base_url userinfo: %s", where, strings.ReplaceAll(text, fragment, "<userinfo>"))
		}
	}
}

// The startup log of a configured provider leaves out a base_url userinfo
// that has no clean split from the rest of the URL.
func TestProviderRegisteredLogOmitsAmbiguousUserinfo(t *testing.T) {
	for _, v := range baseURLsWithAmbiguousUserinfo() {
		t.Run(v.name, func(t *testing.T) {
			logs := captureProviderLogs(t)
			remote := false
			cfg := config.DefaultConfig()
			cfg.Providers = map[string]config.ProviderConfig{
				"custom": {APIFormat: "openai", BaseURL: v.url, APIKey: "operator-key", Models: []string{"m"}, Local: &remote},
			}
			if _, err := NewRegistry(cfg); err != nil {
				t.Fatal("NewRegistry failed")
			}
			out := logs.String()
			if !strings.Contains(out, "provider registered") {
				t.Fatal("the provider was not logged")
			}
			assertNoBaseURLUserinfo(t, "the provider registered log", out, v.fragments)
		})
	}
}

// A request a provider cannot build or send because of its base_url returns
// an error whose body, a 502 for a failed connection, leaves out a userinfo
// that has no clean split from the rest of the URL. The test dialer names the
// address it was asked for, as a real failed connection does, so a piece of
// the userinfo taken for the host or the port would show in the body.
func TestProviderRequestErrorOmitsAmbiguousUserinfo(t *testing.T) {
	refuse := func(_ context.Context, network, addr string) (net.Conn, error) {
		return nil, fmt.Errorf("dial %s %s: refused by the test", network, addr)
	}
	for _, v := range baseURLsWithAmbiguousUserinfo() {
		t.Run(v.name, func(t *testing.T) {
			provider, err := createProvider("vector-test", config.ProviderConfig{
				APIFormat:   "openai",
				BaseURL:     v.url,
				APIKey:      "operator-key",
				Models:      []string{"m"},
				DialContext: refuse,
			})
			if err != nil {
				t.Fatal("createProvider failed")
			}
			req := &models.ChatCompletionRequest{
				Model:    "m",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			}
			_, err = provider.ChatCompletion(context.Background(), req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("ChatCompletion error is a %T, want an API error", err)
			}
			w := httptest.NewRecorder()
			models.WriteError(w, apiErr)
			assertNoBaseURLUserinfo(t, "the error body", w.Body.String(), v.fragments)
		})
	}
}

// The model discovery and connectivity probes of a base_url that does not
// parse are logged without any of its userinfo.
func TestProviderProbeLogsOmitUnparseableUserinfo(t *testing.T) {
	probed := 0
	for _, v := range baseURLsWithAmbiguousUserinfo() {
		if _, err := url.Parse(v.url); err == nil {
			// Probing a URL that parses would dial its host.
			continue
		}
		probed++
		t.Run(v.name, func(t *testing.T) {
			logs := captureProviderLogs(t)
			if got := autoDiscoverModels("custom", &config.ProviderConfig{APIFormat: "openai", BaseURL: v.url}); got != nil {
				t.Fatalf("discovered %d models from a URL that does not parse", len(got))
			}
			connectivityCheck("custom", v.url, "", "")
			out := logs.String()
			if !strings.Contains(out, "auto-discover: failed to reach provider") || !strings.Contains(out, "connectivity check: provider unreachable") {
				t.Fatal("the failed probes were not logged")
			}
			assertNoBaseURLUserinfo(t, "the probe logs", out, v.fragments)
		})
	}
	if probed == 0 {
		t.Fatal("no base_url in the set fails to parse")
	}
}
