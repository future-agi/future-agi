package external

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// countingTransport answers every request in place of the network and counts
// them, so no test here reaches a real provider. It answers status (200 when
// unset) with an empty JSON object.
type countingTransport struct {
	calls  atomic.Int32
	status int
}

func (c *countingTransport) RoundTrip(*http.Request) (*http.Response, error) {
	c.calls.Add(1)
	status := c.status
	if status == 0 {
		status = http.StatusOK
	}
	return &http.Response{
		StatusCode: status,
		Header:     http.Header{"Content-Type": []string{"application/json"}},
		Body:       io.NopCloser(strings.NewReader(`{}`)),
	}, nil
}

// withTransport sends every request g makes, a token request included, through t.
func withTransport(g *ExternalGuardrail, t *countingTransport) *ExternalGuardrail {
	g.client.Transport = t
	if a, ok := g.adapter.(*crowdstrikeAdapter); ok {
		a.transport = t
	}
	return g
}

const syntheticEndpoint = "https://synthetic-host.example.test/check"

// endpointKey is the config key that points provider at an endpoint of its own.
func endpointKey(provider string) string {
	if provider == "crowdstrike" {
		return "base_url"
	}
	return "endpoint"
}

// vendorEndpoint is the endpoint provider calls with no endpoint configured,
// or "" when it has none (azure_content_safety) or no endpoint setting.
func vendorEndpoint(provider string) string {
	if a, ok := buildAdapter(provider, map[string]interface{}{}, nil).(endpointTarget); ok {
		return a.target()
	}
	return ""
}

// missingCredentialConfigs are checks that call the provider's own service
// without a credential it needs on every request. The service would refuse
// every call, so the check can never run as configured.
func missingCredentialConfigs() map[string]map[string]interface{} {
	configs := map[string]map[string]interface{}{
		"lakera":                     {"provider": "lakera"},
		"lakera blank key":           {"provider": "lakera", "api_key": "  "},
		"azure_content_safety":       {"provider": "azure_content_safety"},
		"hiddenlayer":                {"provider": "hiddenlayer"},
		"dynamoai":                   {"provider": "dynamoai"},
		"enkrypt":                    {"provider": "enkrypt"},
		"ibm_ai":                     {"provider": "ibm_ai", "project_id": "synthetic-project"},
		"zscaler":                    {"provider": "zscaler"},
		"zscaler other region":       {"provider": "zscaler", "cloud": "synthetic-host.example.test"},
		"aporia":                     {"provider": "aporia", "project_id": "synthetic-project"},
		"lasso":                      {"provider": "lasso"},
		"grayswan":                   {"provider": "grayswan"},
		"pangea":                     {"provider": "pangea"},
		"pangea other region":        {"provider": "pangea", "domain": "synthetic-host.example.test"},
		"crowdstrike no secret":      {"provider": "crowdstrike", "client_id": "synthetic-id"},
		"crowdstrike no client id":   {"provider": "crowdstrike", "client_secret": "synthetic-secret"},
		"crowdstrike no credentials": {"provider": "crowdstrike"},
	}
	// The provider's own endpoint written out, as the dashboard form stores
	// it (here with a trailing slash), is still the provider's service.
	for provider := range requiredCredentials {
		if endpoint := vendorEndpoint(provider); endpoint != "" {
			configs[provider+" default endpoint written out"] = map[string]interface{}{
				"provider": provider, endpointKey(provider): endpoint + "/",
			}
		}
	}
	return configs
}

func TestExternal_MissingCredentialIsMisconfigured(t *testing.T) {
	for name, cfg := range missingCredentialConfigs() {
		t.Run(name, func(t *testing.T) {
			transport := &countingTransport{}
			g := withTransport(New("test", cfg), transport)
			g.retry = 2
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
			}
			if transport.calls.Load() != 0 {
				t.Fatalf("requests sent = %d, want none", transport.calls.Load())
			}
			for _, value := range []string{"synthetic-host", "synthetic-id", "synthetic-secret", "synthetic-project"} {
				if strings.Contains(result.Message, value) || strings.Contains(result.Err.Error(), value) {
					t.Fatalf("failure names a configured value: %q", result.Err)
				}
			}
		})
	}
}

// Each check missing a credential, and each whose endpoint is not an absolute
// http or https URL, is known before any call never to run; a check that is
// called (optional or present credential, an endpoint of its own) is not, nor
// is one whose provider is unknown, which is reported as such.
func TestExternal_ConfigurationProblemBeforeAnyCall(t *testing.T) {
	// Read through the gateway's interface, as the gateway reads it.
	knownProblem := func(cfg map[string]interface{}) bool {
		c, ok := guardrails.Guardrail(New("test", cfg)).(guardrails.ConfigurationProblemCheck)
		return ok && c.ConfigurationProblem()
	}
	for name, cfg := range missingCredentialConfigs() {
		if !knownProblem(cfg) {
			t.Errorf("%s: ConfigurationProblem=false, want true", name)
		}
	}
	for name, cfg := range map[string]map[string]interface{}{
		"no scheme":          {"provider": "lakera", "api_key": "synthetic-key", "endpoint": "synthetic-host.example.test/check"},
		"not http":           {"provider": "lakera", "api_key": "synthetic-key", "endpoint": "ftp://synthetic-host.example.test/check"},
		"no host":            {"provider": "lakera", "api_key": "synthetic-key", "endpoint": "https:///check"},
		"unparsable port":    {"provider": "ibm_ai", "endpoint": "https://synthetic-host.example.test:port/check"},
		"crowdstrike scheme": {"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": "synthetic-host.example.test"},
	} {
		if !knownProblem(cfg) {
			t.Errorf("%s: ConfigurationProblem=false, want true", name)
		}
	}
	// Adapters with no vendor service of their own build every request URL
	// from their endpoint: one left empty (llama_guard's default) or without
	// a scheme is refused before anything is sent, every time. A negative
	// retry count leaves no attempt at all.
	for name, cfg := range map[string]map[string]interface{}{
		"llama_guard default endpoint": {"provider": "llama_guard"},
		"presidio no scheme":           {"provider": "presidio", "endpoint": "synthetic-host.example.test/x"},
		"bedrock no scheme":            {"provider": "bedrock_guardrails", "endpoint": "synthetic-host.example.test", "guardrail_id": "synthetic"},
		"negative retry":               {"provider": "lakera", "api_key": "synthetic-key", "retry": -1},
	} {
		if !knownProblem(cfg) {
			t.Errorf("%s: ConfigurationProblem=false, want true", name)
		}
	}
	for name, cfg := range map[string]map[string]interface{}{
		"presidio default":         {"provider": "presidio"},
		"bedrock default":          {"provider": "bedrock_guardrails", "guardrail_id": "synthetic"},
		"llama_guard endpoint":     {"provider": "llama_guard", "endpoint": syntheticEndpoint},
		"presidio without key":     {"provider": "presidio", "endpoint": syntheticEndpoint},
		"lakera with key":          {"provider": "lakera", "api_key": "synthetic-key"},
		"custom endpoint, no key":  {"provider": "lakera", "endpoint": syntheticEndpoint},
		"crowdstrike with ids":     {"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret"},
		"pangea with token":        {"provider": "pangea", "token": "synthetic-token"},
		"unknown provider":         {"provider": "synthetic-unknown"},
		"azure with key, endpoint": {"provider": "azure_content_safety", "api_key": "synthetic-key", "endpoint": syntheticEndpoint},
	} {
		if knownProblem(cfg) {
			t.Errorf("%s: ConfigurationProblem=true, want false", name)
		}
	}
}

// An operator's "${NAME}" key with NAME unset is missing too.
func TestExternal_UnsetEnvironmentKeyIsMisconfigured(t *testing.T) {
	t.Setenv("SYNTHETIC_UNSET_GUARDRAIL_KEY", "")
	transport := &countingTransport{}
	g := withTransport(New("test", map[string]interface{}{
		"provider": "lakera", "api_key": "${SYNTHETIC_UNSET_GUARDRAIL_KEY}",
	}), transport)
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) || transport.calls.Load() != 0 {
		t.Fatalf("got err=%v requests=%d, want a configuration failure and no request", result.Err, transport.calls.Load())
	}
}

// A negative retry count leaves no attempt: a configuration failure with
// nothing sent, not an outage fail_open could admit.
func TestExternal_NegativeRetryIsMisconfigured(t *testing.T) {
	transport := &countingTransport{}
	g := withTransport(New("test", map[string]interface{}{
		"provider": "lakera", "api_key": "synthetic-key", "retry": -1,
	}), transport)
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) || transport.calls.Load() != 0 {
		t.Fatalf("got err=%v requests=%d, want a configuration failure and no request", result.Err, transport.calls.Load())
	}
}

// A request with no text passes before the credential is looked at.
func TestExternal_NoTextPassesWithAMissingCredential(t *testing.T) {
	transport := &countingTransport{}
	g := withTransport(New("test", map[string]interface{}{"provider": "lakera"}), transport)
	result := g.Check(context.Background(), makeInput(nil))
	if !result.Pass || result.Err != nil || transport.calls.Load() != 0 {
		t.Fatalf("got pass=%v err=%v requests=%d, want a pass and no request", result.Pass, result.Err, transport.calls.Load())
	}
}

// Providers whose credential is optional still call without one, and a
// provider given its credential is called as before.
func TestExternal_OptionalOrPresentCredentialStillCalls(t *testing.T) {
	for name, cfg := range map[string]map[string]interface{}{
		"presidio without key":    {"provider": "presidio", "endpoint": syntheticEndpoint},
		"llama_guard without key": {"provider": "llama_guard", "endpoint": syntheticEndpoint},
		"bedrock without keys":    {"provider": "bedrock_guardrails", "endpoint": syntheticEndpoint, "guardrail_id": "synthetic"},
		"lakera with key":         {"provider": "lakera", "endpoint": syntheticEndpoint, "api_key": "synthetic-key"},
		"pangea with token":       {"provider": "pangea", "token": "synthetic-token"},
	} {
		t.Run(name, func(t *testing.T) {
			transport := &countingTransport{}
			g := withTransport(New("test", cfg), transport)
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("reported a configuration failure: %v", result.Err)
			}
			if transport.calls.Load() == 0 {
				t.Fatal("the provider was never called")
			}
		})
	}
}

// customEndpointProviders are the providers that need a credential on their
// own service and can be pointed at an endpoint of their own.
func customEndpointProviders() []string {
	var providers []string
	for provider := range requiredCredentials {
		if _, ok := buildAdapter(provider, map[string]interface{}{}, nil).(endpointTarget); ok {
			providers = append(providers, provider)
		}
	}
	return providers
}

// A check pointed at an endpoint of its own (self-hosted or proxied) may need
// no credential: it is called without one, as before the credential rule.
func TestExternal_CustomEndpointWithoutCredentialIsCalled(t *testing.T) {
	providers := customEndpointProviders()
	if len(providers) < 10 {
		t.Fatalf("custom-endpoint providers = %v, want every provider with an endpoint setting", providers)
	}
	for _, provider := range providers {
		t.Run(provider, func(t *testing.T) {
			transport := &countingTransport{}
			g := withTransport(New("test", map[string]interface{}{
				"provider": provider, endpointKey(provider): syntheticEndpoint,
			}), transport)
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("reported a configuration failure: %v", result.Err)
			}
			if transport.calls.Load() == 0 {
				t.Fatal("the configured endpoint was never called")
			}
		})
	}
}

// A configured endpoint of its own that answers 401 or 403 refuses the check
// as configured on every call: a configuration failure, with no retry and a
// message that names neither the endpoint nor the status. CrowdStrike's
// refusal comes from its token request.
func TestExternal_CustomEndpointRefusalIsMisconfigured(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		for name, cfg := range map[string]map[string]interface{}{
			"ibm_ai without key":      {"provider": "ibm_ai", "endpoint": syntheticEndpoint},
			"lakera with key":         {"provider": "lakera", "endpoint": syntheticEndpoint, "api_key": "synthetic-key"},
			"crowdstrike without ids": {"provider": "crowdstrike", "base_url": syntheticEndpoint},
		} {
			t.Run(fmt.Sprintf("%s/%d", name, status), func(t *testing.T) {
				transport := &countingTransport{status: status}
				g := withTransport(New("test", cfg), transport)
				g.retry = 2
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
					t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
				}
				if transport.calls.Load() != 1 {
					t.Fatalf("requests sent = %d, want 1 (no retry)", transport.calls.Load())
				}
				for _, value := range []string{"synthetic-host", "synthetic-key", fmt.Sprint(status)} {
					if strings.Contains(result.Message, value) || strings.Contains(result.Err.Error(), value) {
						t.Fatalf("failure names %q: %q", value, result.Err)
					}
				}
			})
		}
	}
}

// A configured endpoint of its own that is unavailable is an outage, which
// fail_open may admit, whether or not a credential is configured.
func TestExternal_CustomEndpointOutageIsNotMisconfigured(t *testing.T) {
	for _, status := range []int{http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable} {
		for name, cfg := range map[string]map[string]interface{}{
			"ibm_ai without key": {"provider": "ibm_ai", "endpoint": syntheticEndpoint},
			"lakera with key":    {"provider": "lakera", "endpoint": syntheticEndpoint, "api_key": "synthetic-key"},
		} {
			t.Run(fmt.Sprintf("%s/%d", name, status), func(t *testing.T) {
				transport := &countingTransport{status: status}
				g := withTransport(New("test", cfg), transport)
				g.retry = 1
				result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
				if result.Pass || result.Err == nil {
					t.Fatalf("got pass=%v err=%v, want an execution failure", result.Pass, result.Err)
				}
				if errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
					t.Fatalf("an unavailable endpoint reported a configuration failure: %v", result.Err)
				}
				if transport.calls.Load() != 2 {
					t.Fatalf("requests sent = %d, want 2 (one retry)", transport.calls.Load())
				}
			})
		}
	}
}

// The provider's own service answering 401 or 403 to a configured credential
// stays an execution failure, as before: only a configured endpoint of its
// own is classified by its answer.
func TestExternal_VendorEndpointRefusalStaysExecutionFailure(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			transport := &countingTransport{status: status}
			g := withTransport(New("test", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key"}), transport)
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || result.Err == nil || errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want an execution failure", result.Pass, result.Err)
			}
		})
	}
}
