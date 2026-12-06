package external

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// vendorSpellings are ways of writing provider's own endpoint that send the
// same call to the same host: the default port written out, the host in upper
// case or with a trailing dot, and for IBM the version query it appends
// itself.
func vendorSpellings(t *testing.T, provider string) map[string]string {
	t.Helper()
	vendor := vendorEndpoint(provider)
	u, err := url.Parse(vendor)
	if err != nil {
		t.Fatalf("vendor endpoint %q: %v", vendor, err)
	}
	spell := func(host string) string {
		v := *u
		v.Host = host
		return v.String()
	}
	spellings := map[string]string{
		"default port": spell(u.Hostname() + ":443"),
		"upper case":   strings.ToUpper(u.Scheme) + "://" + strings.ToUpper(u.Host) + u.Path,
		"trailing dot": spell(u.Hostname() + "."),
	}
	if provider == "ibm_ai" {
		spellings["version query"] = vendor + "?version=2024-03-14"
	}
	return spellings
}

// A spelling of the provider's own endpoint is the provider's own endpoint:
// a missing credential is refused before anything is sent, as with no
// endpoint configured.
func TestExternal_VendorEndpointSpellingsKeepTheCredentialRule(t *testing.T) {
	for _, provider := range customEndpointProviders() {
		if vendorEndpoint(provider) == "" {
			continue
		}
		for name, endpoint := range vendorSpellings(t, provider) {
			t.Run(provider+"/"+name, func(t *testing.T) {
				transport := &countingTransport{}
				g := withTransport(New("test", map[string]interface{}{
					"provider": provider, endpointKey(provider): endpoint, "project_id": "synthetic-project",
				}), transport)
				if g.customEndpoint {
					t.Fatalf("%q counts as an endpoint of its own", endpoint)
				}
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) || transport.calls.Load() != 0 {
					t.Fatalf("err=%v requests=%d, want a configuration failure and no request", result.Err, transport.calls.Load())
				}
			})
		}
	}
}

// With a key configured, the provider's own service answering 401 or 403 is
// an execution failure (an outage) however its endpoint is written: the same
// call is classified the same way.
func TestExternal_VendorEndpointSpellingRefusalStaysExecutionFailure(t *testing.T) {
	for _, provider := range []string{"lakera", "ibm_ai"} {
		for name, endpoint := range vendorSpellings(t, provider) {
			for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
				t.Run(fmt.Sprintf("%s/%s/%d", provider, name, status), func(t *testing.T) {
					transport := &countingTransport{status: status}
					g := withTransport(New("test", map[string]interface{}{
						"provider": provider, "endpoint": endpoint, "api_key": "synthetic-key", "project_id": "synthetic-project",
					}), transport)
					result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
					if result.Pass || result.Err == nil || errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
						t.Fatalf("got pass=%v err=%v, want an execution failure", result.Pass, result.Err)
					}
				})
			}
		}
	}
}

// Another host, port, path, path case, query or scheme, or user info, is an
// endpoint of its own: each sends a different request. A fragment is not (see
// TestExternal_FragmentDoesNotMakeTheVendorEndpointCustom).
func TestExternal_OtherEndpointsStayCustom(t *testing.T) {
	vendor := vendorEndpoint("lakera")
	for _, endpoint := range []string{
		syntheticEndpoint,
		strings.Replace(vendor, "https://", "http://", 1),
		strings.Replace(vendor, "https://", "https://synthetic-user@", 1),
		vendor + "/synthetic-path",
		strings.Replace(vendor, ".ai", ".ai:8443", 1),
		strings.Replace(vendor, "/guard", "/Guard", 1),
		vendor + "?synthetic=1",
	} {
		g := New("test", map[string]interface{}{"provider": "lakera", "endpoint": endpoint})
		if !g.customEndpoint {
			t.Errorf("%q counts as the provider's own endpoint", endpoint)
		}
	}
}

// CrowdStrike appends its token and check paths to the configured base URL,
// so a query on the vendor's own host moves those paths out of the request
// path: a different request, an endpoint of its own. A fragment is never sent,
// so it names the vendor's own host and resource: the vendor's endpoint (the
// check is still refused, as the paths CrowdStrike appends would land in the
// fragment; see TestExternal_FragmentBeforeAnAppendedPathIsRefused). IBM's
// own version query matches its default endpoint; any other query does not.
func TestExternal_QueryAndFragmentAreSignificant(t *testing.T) {
	for _, tc := range []struct {
		provider, endpoint string
		custom             bool
	}{
		{"crowdstrike", vendorEndpoint("crowdstrike") + "?synthetic", true},
		{"crowdstrike", vendorEndpoint("crowdstrike") + "#synthetic", false},
		{"crowdstrike", vendorEndpoint("crowdstrike") + "/", false},
		{"ibm_ai", vendorEndpoint("ibm_ai") + "?version=2023-05-29", false},
		{"ibm_ai", vendorEndpoint("ibm_ai") + "?version=2024-03-14&synthetic=1", true},
	} {
		g := New("test", map[string]interface{}{"provider": tc.provider, endpointKey(tc.provider): tc.endpoint})
		if g.customEndpoint != tc.custom {
			t.Errorf("%s %q: custom=%v, want %v", tc.provider, tc.endpoint, g.customEndpoint, tc.custom)
		}
	}
}

// staleTokenTransport stands in for CrowdStrike: it issues access tokens
// token-1, token-2, ... and refuses (401) a check request carrying a token in
// refuse. It records the token each check request carried.
type staleTokenTransport struct {
	mu     sync.Mutex
	issued int
	refuse map[string]bool
	checks []string
}

func tokenTestResponse(status int, body string) *http.Response {
	return &http.Response{
		StatusCode: status,
		Header:     http.Header{"Content-Type": []string{"application/json"}},
		Body:       io.NopCloser(strings.NewReader(body)),
	}
}

func (s *staleTokenTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if strings.HasSuffix(r.URL.Path, "/oauth2/token") {
		s.issued++
		return tokenTestResponse(http.StatusOK, fmt.Sprintf(`{"access_token":"token-%d","expires_in":1800}`, s.issued)), nil
	}
	token := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	s.checks = append(s.checks, token)
	if s.refuse[token] {
		return tokenTestResponse(http.StatusUnauthorized, `{}`), nil
	}
	return tokenTestResponse(http.StatusOK, `{"status":"ok","summary":"","result":{"blocked":false}}`), nil
}

func (s *staleTokenTransport) snapshot() (int, []string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.issued, append([]string(nil), s.checks...)
}

func crowdstrikeWithTransport(baseURL string, transport http.RoundTripper) *ExternalGuardrail {
	g := New("test", map[string]interface{}{
		"provider": "crowdstrike", "base_url": baseURL,
		"client_id": "synthetic-id", "client_secret": "synthetic-secret",
	})
	g.client.Transport = transport
	g.adapter.(*crowdstrikeAdapter).transport = transport
	return g
}

// A cached CrowdStrike access token that the check endpoint refuses (revoked
// before its local expiry) is dropped, and the check is tried once more with
// a new token, which the client credentials can still get. Without that, a
// configured endpoint's refusal was a configuration failure until the cached
// token expired.
func TestCrowdstrikeRefusedCachedTokenIsRefreshedOnce(t *testing.T) {
	for _, baseURL := range []string{syntheticEndpoint, vendorEndpoint("crowdstrike")} {
		t.Run(baseURL, func(t *testing.T) {
			transport := &staleTokenTransport{refuse: map[string]bool{}}
			g := crowdstrikeWithTransport(baseURL, transport)
			input := makeInput([]models.Message{makeMsg("user", "hi")})

			if result := g.Check(context.Background(), input); !result.Pass || result.Err != nil {
				t.Fatalf("first check: pass=%v err=%v", result.Pass, result.Err)
			}
			transport.mu.Lock()
			transport.refuse["token-1"] = true // revoked while still cached
			transport.mu.Unlock()

			result := g.Check(context.Background(), input)
			if !result.Pass || result.Err != nil {
				t.Fatalf("check after the revocation: pass=%v err=%v, want a pass with a new token", result.Pass, result.Err)
			}
			issued, checks := transport.snapshot()
			if issued != 2 || strings.Join(checks, ",") != "token-1,token-1,token-2" {
				t.Fatalf("tokens issued=%d check requests=%v, want 2 and token-1,token-1,token-2", issued, checks)
			}
			// The new token is cached in turn.
			if result := g.Check(context.Background(), input); !result.Pass {
				t.Fatalf("third check: %v", result.Err)
			}
			if issued, _ := transport.snapshot(); issued != 2 {
				t.Fatalf("tokens issued=%d, want the new token reused", issued)
			}
		})
	}
}

// A new token that is refused too is not retried again: at a configured
// endpoint of its own that is a configuration failure, as before.
func TestCrowdstrikeRefusedNewTokenIsMisconfiguredAtACustomEndpoint(t *testing.T) {
	transport := &staleTokenTransport{refuse: map[string]bool{"token-1": true, "token-2": true, "token-3": true}}
	g := crowdstrikeWithTransport(syntheticEndpoint, transport)
	g.retry = 2
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
		t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
	}
	if issued, checks := transport.snapshot(); issued != 2 || len(checks) != 2 {
		t.Fatalf("tokens issued=%d check requests=%v, want 2 of each (one refresh, no retry)", issued, checks)
	}
}

// At the provider's own service, a new token that is refused too ends the
// check as well, with configured retries left: at most one refresh per check,
// and the refusal stays an execution failure (an outage), as before.
func TestCrowdstrikeRefusedNewTokenAtTheVendorRefreshesOnce(t *testing.T) {
	transport := &staleTokenTransport{refuse: map[string]bool{"token-1": true, "token-2": true, "token-3": true, "token-4": true}}
	g := crowdstrikeWithTransport(vendorEndpoint("crowdstrike"), transport)
	g.retry = 2
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Pass || result.Err == nil || errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
		t.Fatalf("got pass=%v err=%v, want an execution failure", result.Pass, result.Err)
	}
	if issued, checks := transport.snapshot(); issued != 2 || len(checks) != 2 {
		t.Fatalf("tokens issued=%d check requests=%v, want 2 of each (one refresh)", issued, checks)
	}
}

// Concurrent checks refused with the same cached token refresh it once: the
// first drops it and gets a new one, the others find the new one cached.
func TestCrowdstrikeConcurrentRefusalsRefreshOnce(t *testing.T) {
	transport := &staleTokenTransport{refuse: map[string]bool{}}
	g := crowdstrikeWithTransport(vendorEndpoint("crowdstrike"), transport)
	input := makeInput([]models.Message{makeMsg("user", "hi")})
	if result := g.Check(context.Background(), input); !result.Pass {
		t.Fatalf("first check: %v", result.Err)
	}
	transport.mu.Lock()
	transport.refuse["token-1"] = true // revoked while still cached
	transport.mu.Unlock()

	var wg sync.WaitGroup
	results := make([]*guardrails.CheckResult, 16)
	for i := range results {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i] = g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
		}(i)
	}
	wg.Wait()
	for i, result := range results {
		if !result.Pass || result.Err != nil {
			t.Fatalf("check %d: pass=%v err=%v, want a pass with the new token", i, result.Pass, result.Err)
		}
	}
	if issued, _ := transport.snapshot(); issued != 2 {
		t.Fatalf("tokens issued=%d, want 2 (one refresh for every refused check)", issued)
	}
}

// failingTransport fails every request before any response, as a refused
// connection or a failed TLS handshake does.
type failingTransport struct{}

func (failingTransport) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, errors.New("synthetic connection failure")
}

// A transport error names the request URL. The check's error, which the
// gateway logs, keeps its scheme, host and path only: user info, a query and
// a fragment can carry a credential.
func TestExternalTransportErrorNamesNoEndpointCredential(t *testing.T) {
	for _, tc := range []struct{ provider, endpoint string }{
		{"lakera", "https://synthetic-host.example.test/check?sig=synthetic-signature#synthetic-fragment"},
		{"lakera", "https://synthetic-user:synthetic-password@synthetic-host.example.test/check"},
		{"crowdstrike", "https://synthetic-host.example.test?sig=synthetic-signature"},
	} {
		g := New("test", map[string]interface{}{
			"provider": tc.provider, endpointKey(tc.provider): tc.endpoint,
			"api_key": "synthetic-key", "client_id": "synthetic-id", "client_secret": "synthetic-secret",
		})
		g.client.Transport = failingTransport{}
		if a, ok := g.adapter.(*crowdstrikeAdapter); ok {
			a.transport = failingTransport{}
		}
		result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
		if result.Err == nil {
			t.Fatalf("%s: want a failure", tc.endpoint)
		}
		for _, text := range []string{result.Err.Error(), result.Message} {
			for _, secret := range []string{"synthetic-signature", "synthetic-fragment", "synthetic-user", "synthetic-password"} {
				if strings.Contains(text, secret) {
					t.Fatalf("%s: error text %q names %q", tc.endpoint, text, secret)
				}
			}
		}
		if !strings.Contains(result.Err.Error(), "synthetic-host.example.test") {
			t.Fatalf("error text %q lost the host", result.Err.Error())
		}
	}
}
