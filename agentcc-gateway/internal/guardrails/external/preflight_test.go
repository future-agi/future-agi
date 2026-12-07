package external

import (
	"context"
	"errors"
	"io"
	"math"
	"net/http"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// configurationProblem reads ConfigurationProblem through the gateway's
// interface, as the gateway reads it.
func configurationProblem(g *ExternalGuardrail) bool {
	c, ok := guardrails.Guardrail(g).(guardrails.ConfigurationProblemCheck)
	return ok && c.ConfigurationProblem()
}

// A request the adapter builds that could never be sent is known when the
// check is built, for every adapter, the ones whose region or domain builds
// the URL (pangea, zscaler) included: a URL that does not parse, a credential
// net/http refuses to put in a header. Each is a configuration failure with
// nothing sent and no configured value named.
func TestPreflightFindsRequestsThatCanNeverBeSent(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  map[string]interface{}
	}{
		{"pangea domain with a space", map[string]interface{}{"provider": "pangea", "token": "synthetic-token", "domain": "synthetic host.example.test"}},
		{"zscaler cloud with a space", map[string]interface{}{"provider": "zscaler", "api_key": "synthetic-key", "cloud": "synthetic host.example.test"}},
		{"key with a line break", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key\nX-Injected: 1"}},
		{"token with a carriage return", map[string]interface{}{"provider": "pangea", "token": "synthetic-token\r"}},
		{"zscaler account id with a line break", map[string]interface{}{"provider": "zscaler", "api_key": "synthetic-key", "tenant_id": "synthetic\nvalue"}},
		{"bedrock key with a line break", map[string]interface{}{"provider": "bedrock_guardrails", "endpoint": syntheticEndpoint, "guardrail_id": "synthetic", "access_key": "synthetic\nkey"}},
		{"llama_guard key with a NUL", map[string]interface{}{"provider": "llama_guard", "endpoint": syntheticEndpoint, "api_key": "synthetic\x00key"}},
		{"crowdstrike base url with a space", map[string]interface{}{"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": "https://synthetic host.example.test"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			transport := &countingTransport{}
			g := withTransport(New("test", tc.cfg), transport)
			if !configurationProblem(g) {
				t.Fatal("ConfigurationProblem=false, want true")
			}
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
			}
			if transport.calls.Load() != 0 {
				t.Fatalf("requests sent = %d, want none", transport.calls.Load())
			}
			if strings.Contains(result.Message, "synthetic") || strings.Contains(result.Err.Error(), "synthetic") {
				t.Fatalf("failure names a configured value: %q", result.Err)
			}
		})
	}
}

// Bedrock's guardrail id and version are escaped into their path segments:
// one with a "%", "/" or "?" in it builds a usable URL that keeps it there,
// so the check is called, not refused or sent elsewhere.
func TestBedrockEscapesGuardrailIDAndVersion(t *testing.T) {
	cfg := map[string]interface{}{
		"provider": "bedrock_guardrails", "endpoint": syntheticEndpoint,
		"guardrail_id": "synthetic%zz/x", "guardrail_version": "DRAFT?v=1",
	}
	g := New("test", cfg)
	if configurationProblem(g) {
		t.Fatal("ConfigurationProblem=true, want the escaped id called")
	}
	req, err := g.adapter.buildRequest(context.Background(), "hi")
	if err != nil {
		t.Fatal(err)
	}
	if want := "/check/guardrail/synthetic%25zz%2Fx/version/DRAFT%3Fv=1/apply"; req.URL.EscapedPath() != want || req.URL.RawQuery != "" {
		t.Fatalf("path %q query %q, want %q and no query", req.URL.EscapedPath(), req.URL.RawQuery, want)
	}
	transport := &countingTransport{}
	withTransport(g, transport).Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if transport.calls.Load() != 1 {
		t.Fatalf("requests sent = %d, want 1", transport.calls.Load())
	}
}

// CrowdStrike's preflight builds its token and check requests without asking
// for a token: building the check sends nothing and caches nothing.
func TestCrowdstrikePreflightSendsNothing(t *testing.T) {
	transport := &countingTransport{}
	a := newCrowdstrikeAdapter(map[string]interface{}{"client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": syntheticEndpoint})
	a.transport = transport
	if err := preflight(a, nil); err != nil {
		t.Fatalf("preflight = %v, want none", err)
	}
	if transport.calls.Load() != 0 || a.cachedToken != "" {
		t.Fatalf("requests sent = %d, cached token %q; want none", transport.calls.Load(), a.cachedToken)
	}
}

// An organization's check whose endpoint host is an address its network
// guard refuses before any lookup (loopback, link-local, metadata, private
// unless allowed) can never reach it: a configuration problem when the check
// is built, not an outage at call time. A name is left to the guard when the
// request is sent, and the operator's own checks are not guarded.
func TestExternalForOrgLiteralDestinationIsAConfigurationProblem(t *testing.T) {
	for _, tc := range []struct {
		endpoint                string
		refused, refusedPrivate bool // allowPrivate false, true
	}{
		{"http://127.0.0.1:9", true, true},
		{"http://[::1]:9/x", true, true},
		{"http://169.254.169.254/latest", true, true},
		{"http://metadata.google.internal", true, true},
		{"http://10.0.0.5:9", true, false},
		{"http://localhost:9", false, false},
		{syntheticEndpoint, false, false},
	} {
		for _, allowPrivate := range []bool{false, true} {
			want := tc.refused
			if allowPrivate {
				want = tc.refusedPrivate
			}
			for _, cfg := range []map[string]interface{}{
				{"provider": "presidio", "endpoint": tc.endpoint},
				{"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": tc.endpoint},
			} {
				g := NewForOrg("org-check", cfg, allowPrivate)
				if got := configurationProblem(g); got != want {
					t.Errorf("%v allowPrivate=%v: ConfigurationProblem=%v, want %v", cfg, allowPrivate, got, want)
				}
				if !want {
					continue
				}
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) || !strings.Contains(result.Message, "not allowed") {
					t.Errorf("%v allowPrivate=%v: got %q (%v), want the refusal as a configuration failure", cfg, allowPrivate, result.Message, result.Err)
				}
			}
		}
		if g := New("operator-check", map[string]interface{}{"provider": "presidio", "endpoint": tc.endpoint}); configurationProblem(g) {
			t.Errorf("operator check at %s: ConfigurationProblem=true, want it called", tc.endpoint)
		}
	}
}

// A port outside 1-65535 parses (Go's URL parser checks only that it is
// digits) but no request can reach it: the built URL is judged at build, so
// such an endpoint is a configuration problem with nothing sent, never a dial
// error fail_open could admit as an outage.
func TestPreflightRefusesAPortOutOfRange(t *testing.T) {
	for _, port := range []string{"65536", "0", "99999"} {
		endpoint := "https://synthetic-host.example.test:" + port + "/check"
		for _, cfg := range []map[string]interface{}{
			{"provider": "lakera", "api_key": "synthetic-key", "endpoint": endpoint},
			{"provider": "presidio", "endpoint": endpoint},
			{"provider": "llama_guard", "endpoint": endpoint},
			{"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": "https://synthetic-host.example.test:" + port},
		} {
			t.Run(port+"/"+cfg["provider"].(string), func(t *testing.T) {
				transport := &countingTransport{}
				g := withTransport(New("test", cfg), transport)
				if !configurationProblem(g) {
					t.Fatal("ConfigurationProblem=false, want true")
				}
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
					t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
				}
				if transport.calls.Load() != 0 {
					t.Fatalf("requests sent = %d, want none", transport.calls.Load())
				}
			})
		}
	}
	// The edges of the range are usable.
	for _, port := range []string{"1", "65535"} {
		g := New("test", map[string]interface{}{"provider": "presidio", "endpoint": "https://synthetic-host.example.test:" + port + "/check"})
		if configurationProblem(g) {
			t.Errorf("port %s: ConfigurationProblem=true, want it called", port)
		}
	}
}

// A fragment on the provider's own endpoint is never sent, so the check still
// calls the provider's own service: without its key it is known at build
// never to run (the missing-credential rule applies, and with it the move of
// a blocking post rule to the pre stage), not called as an endpoint of its
// own.
func TestExternal_FragmentDoesNotMakeTheVendorEndpointCustom(t *testing.T) {
	for _, provider := range []string{"lakera", "crowdstrike"} {
		for _, fragment := range []string{"#synthetic", "#"} {
			t.Run(provider+fragment, func(t *testing.T) {
				transport := &countingTransport{}
				g := withTransport(New("test", map[string]interface{}{
					"provider": provider, endpointKey(provider): vendorEndpoint(provider) + fragment,
				}), transport)
				if g.customEndpoint {
					t.Fatal("the vendor endpoint with a fragment counts as an endpoint of its own")
				}
				if !configurationProblem(g) {
					t.Fatal("ConfigurationProblem=false, want the missing key known at build")
				}
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) || transport.calls.Load() != 0 {
					t.Fatalf("err=%v requests=%d, want a configuration failure and no request", result.Err, transport.calls.Load())
				}
			})
		}
	}
}

// targetTransport answers every request in place of the network, with an
// access token for a token request and an empty JSON object otherwise, and
// records each request's target: its path, "?" and its query.
type targetTransport struct {
	mu      sync.Mutex
	targets []string
}

func (tt *targetTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	tt.mu.Lock()
	tt.targets = append(tt.targets, r.URL.EscapedPath()+"?"+r.URL.RawQuery)
	tt.mu.Unlock()
	body := `{}`
	if strings.HasSuffix(r.URL.Path, "/oauth2/token") {
		body = `{"access_token":"synthetic-token","expires_in":1800}`
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": []string{"application/json"}},
		Body:       io.NopCloser(strings.NewReader(body)),
	}, nil
}

func (tt *targetTransport) sent() []string {
	tt.mu.Lock()
	defer tt.mu.Unlock()
	return append([]string(nil), tt.targets...)
}

// An adapter that appends its own path or query to its endpoint (CrowdStrike
// its token and check paths, Aporia its validation path, IBM its version
// query, Lasso /classify) would append it inside a fragment, which is never
// sent: the request would go to the endpoint's own resource. Such an endpoint
// is refused when the check is built, with its credentials present: a
// configuration problem with nothing sent. Without the fragment, each sends
// to the path it appends.
func TestExternal_FragmentBeforeAnAppendedPathIsRefused(t *testing.T) {
	for _, tc := range []struct {
		provider string
		cfg      func() map[string]interface{}
		base     string   // the provider's own endpoint, as the dashboard writes it
		wire     []string // the targets a check sends to without a fragment
	}{
		{"crowdstrike", func() map[string]interface{} {
			return map[string]interface{}{"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret"}
		}, "https://api.crowdstrike.com", []string{"/oauth2/token?", "/aidr/aiguard/v1/guard_chat_completions?"}},
		{"aporia", func() map[string]interface{} {
			return map[string]interface{}{"provider": "aporia", "api_key": "synthetic-key", "project_id": "synthetic-project"}
		}, "https://gr-prd.aporia.com", []string{"/synthetic-project/validate?"}},
		{"ibm_ai", func() map[string]interface{} {
			return map[string]interface{}{"provider": "ibm_ai", "api_key": "synthetic-key", "project_id": "synthetic-project"}
		}, "https://us-south.ml.cloud.ibm.com/ml/v1/text/chat", []string{"/ml/v1/text/chat?version=2024-03-14"}},
		{"lasso", func() map[string]interface{} {
			return map[string]interface{}{"provider": "lasso", "api_key": "synthetic-key"}
		}, "https://server.lasso.security/gateway/v3", []string{"/gateway/v3/classify?"}},
	} {
		for _, fragment := range []string{"", "#synthetic", "#"} {
			t.Run(tc.provider+fragment, func(t *testing.T) {
				cfg := tc.cfg()
				cfg[endpointKey(tc.provider)] = tc.base + fragment
				transport := &targetTransport{}
				g := New("test", cfg)
				g.client.Transport = transport
				if a, ok := g.adapter.(*crowdstrikeAdapter); ok {
					a.transport = transport
				}
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if fragment == "" {
					if configurationProblem(g) || g.customEndpoint {
						t.Fatalf("ConfigurationProblem=%v custom=%v, want the provider's own endpoint called", configurationProblem(g), g.customEndpoint)
					}
					if got := transport.sent(); strings.Join(got, " ") != strings.Join(tc.wire, " ") {
						t.Fatalf("sent to %v, want %v", got, tc.wire)
					}
					return
				}
				if !configurationProblem(g) {
					t.Fatal("ConfigurationProblem=false, want the fragment refused at build")
				}
				if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
					t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
				}
				if got := transport.sent(); len(got) != 0 {
					t.Fatalf("sent to %v, want nothing sent", got)
				}
				if strings.Contains(result.Message, "synthetic") || strings.Contains(result.Err.Error(), "synthetic") {
					t.Fatalf("failure names a configured value: %q", result.Err)
				}
			})
		}
	}
}

// Lasso's dashboard default with a fragment is still Lasso's own endpoint:
// /classify is appended to what precedes the fragment, so with no key the
// missing-credential rule applies, as it does to the default itself.
func TestLasso_DefaultEndpointWithAFragmentKeepsTheCredentialRule(t *testing.T) {
	for _, fragment := range []string{"#synthetic", "#"} {
		g := New("test", map[string]interface{}{"provider": "lasso", "endpoint": "https://server.lasso.security/gateway/v3" + fragment})
		if g.customEndpoint || !g.MissingCredential() || !configurationProblem(g) {
			t.Errorf("%s: custom=%v missing credential=%v problem=%v; want the provider's own endpoint, its key missing", fragment, g.customEndpoint, g.MissingCredential(), configurationProblem(g))
		}
	}
}

// A retry count up to the largest int is capped, so the attempt count does
// not overflow to none.
func TestExternalRetryIsCapped(t *testing.T) {
	for _, retry := range []interface{}{math.MaxInt, 1e300} {
		g := New("test", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key", "retry": retry})
		if g.retry != guardrails.MaxRetries || configurationProblem(g) {
			t.Fatalf("retry %v: got %d (problem=%v), want %d and no problem", retry, g.retry, configurationProblem(g), guardrails.MaxRetries)
		}
	}
}
