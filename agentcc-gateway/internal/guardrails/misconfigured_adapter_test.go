package guardrails_test

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	fi "github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// refusingPath is the path on the test endpoint that answers 401 instead of
// the 503 every other path answers.
const refusingPath = "/refuse"

// misconfiguredAdapterCase is one adapter configured so that it fails as
// misconfigured only once it is called (its endpoint refuses it) or, for the
// outage rows, configured correctly against an endpoint that is unavailable.
// build gets that endpoint's URL; every adapter is named "check". A config
// known before any call never to run is in knownMisconfiguredAdapters instead.
type misconfiguredAdapterCase struct {
	name          string
	misconfigured bool
	build         func(unavailableURL string) g.Guardrail
}

func misconfiguredAdapterCases() []misconfiguredAdapterCase {
	return []misconfiguredAdapterCase{
		{"external configured endpoint refuses", true, func(unavailableURL string) g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "ibm_ai", "endpoint": unavailableURL + refusingPath})
		}},
		{"webhook outage", false, func(unavailableURL string) g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": unavailableURL})
		}},
		{"external configured endpoint outage", false, func(unavailableURL string) g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "ibm_ai", "endpoint": unavailableURL})
		}},
	}
}

// unsetKeyVariable names an environment variable the tests set to empty, for
// an operator's "${NAME}" credential whose variable is unset.
const unsetKeyVariable = "SYNTHETIC_UNSET_GUARDRAIL_KEY"

// knownMisconfiguredAdapters are the real check types configured so that it
// is known, without any call, that they can never run: a missing or unusable
// url, a missing credential (empty, or an unset "${NAME}"), an unusable or
// empty endpoint, missing keys or ids, a duplicate id, an unusable base_url,
// a method net/http refuses or a negative retry count. An
// external check whose provider is unknown is decided the same way (see
// misconfigured_unknown_provider_test.go).
func knownMisconfiguredAdapters() map[string]func() g.Guardrail {
	return map[string]func() g.Guardrail{
		"webhook empty url": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": ""})
		},
		"webhook unparsable url": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "http://synthetic-host.example.test:port/check"})
		},
		// No endpoint of its own: the check calls the provider's service,
		// which needs the key. (One pointed at an endpoint of its own is
		// called without a key; see the external package's tests.)
		"external missing api_key": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera"})
		},
		"external unset environment key": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera", "api_key": "${" + unsetKeyVariable + "}"})
		},
		"external unusable endpoint": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key", "endpoint": "synthetic-host.example.test/check"})
		},
		"futureagi missing keys": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{"eval_id": "15"}, false)
		},
		"futureagi missing eval_id": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{"api_key": "synthetic-key", "secret_key": "synthetic-secret"}, false)
		},
		"futureagi duplicate eval_id": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_ids": []interface{}{"15", "15"}, "api_key": "synthetic-key", "secret_key": "synthetic-secret",
			}, false)
		},
		"futureagi unusable base_url": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key", "secret_key": "synthetic-secret",
				"base_url": "ftp://synthetic-host.example.test",
			}, false)
		},
		"futureagi negative retry": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key", "secret_key": "synthetic-secret",
				"base_url": "https://synthetic-host.example.test", "retry": -1,
			}, false)
		},
		// Adapters that build every request URL from their endpoint and have
		// no vendor service to fall back on: llama_guard with its default
		// (empty) endpoint, presidio and bedrock with no scheme.
		"llama_guard default endpoint": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "llama_guard"})
		},
		"presidio schemeless endpoint": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "presidio", "endpoint": "synthetic-host.example.test/x"})
		},
		"bedrock schemeless endpoint": func() g.Guardrail {
			return external.New("check", map[string]interface{}{
				"provider": "bedrock_guardrails", "endpoint": "synthetic-host.example.test", "guardrail_id": "synthetic",
			})
		},
		"external negative retry": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key", "retry": -1})
		},
		"webhook negative retry": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "https://synthetic-host.example.test/check", "retry": -1})
		},
		"webhook invalid method": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "https://synthetic-host.example.test/check", "method": "PO ST"})
		},
		// Requests that could never be sent, found by building them when the
		// check is built: a host that does not parse in a region or domain,
		// a credential or header net/http refuses, and an organization's
		// endpoint on an address its network guard refuses before any lookup.
		"pangea unparsable domain": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "pangea", "token": "synthetic-token", "domain": "synthetic host.example.test"})
		},
		"zscaler unparsable cloud": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "zscaler", "api_key": "synthetic-key", "cloud": "synthetic host.example.test"})
		},
		"external key with a line break": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key\nX-Injected: 1"})
		},
		"external org endpoint on loopback": func() g.Guardrail {
			return external.NewForOrg("check", map[string]interface{}{"provider": "presidio", "endpoint": "http://127.0.0.1:9"}, false)
		},
		"webhook header name with a space": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "https://synthetic-host.example.test/check", "headers": map[string]interface{}{"X Synthetic": "v"}})
		},
		"webhook header value with a line break": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "https://synthetic-host.example.test/check", "headers": map[string]interface{}{"Authorization": "Bearer synthetic\nX-Injected: 1"}})
		},
		"webhook org url on a metadata address": func() g.Guardrail {
			return webhook.NewForOrg("check", map[string]interface{}{"url": "http://169.254.169.254/latest/meta-data/"}, false)
		},
		"futureagi keys of whitespace": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{"eval_id": "15", "api_key": "  ", "secret_key": "  "}, false)
		},
		"futureagi key with a line break": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key\nX-Injected: 1", "secret_key": "synthetic-secret",
				"base_url": "https://synthetic-host.example.test",
			}, false)
		},
		"futureagi org base_url on loopback": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key", "secret_key": "synthetic-secret",
				"base_url": "http://127.0.0.1:9",
			}, false)
		},
		// A port outside 1-65535 parses but can never be dialled: a
		// configuration problem, never an outage fail_open could admit.
		"external endpoint port 65536": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key", "endpoint": "https://synthetic-host.example.test:65536/check"})
		},
		"external endpoint port 0": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "presidio", "endpoint": "http://synthetic-host.example.test:0"})
		},
		"futureagi base_url port 99999": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key", "secret_key": "synthetic-secret",
				"base_url": "https://synthetic-host.example.test:99999",
			}, false)
		},
		"webhook url port 65536": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "https://synthetic-host.example.test:65536/check"})
		},
		// A port marker with no digits after it parses with no port, but
		// the request drops it and dials the port before it.
		"futureagi base_url port 65536 with a trailing colon": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key", "secret_key": "synthetic-secret",
				"base_url": "https://synthetic-host.example.test:65536:",
			}, false)
		},
		"webhook url port 65536 with a trailing colon": func() g.Guardrail {
			return webhook.New("check", map[string]interface{}{"url": "https://synthetic-host.example.test:65536:/check"})
		},
		// An adapter that appends its own path or query to its endpoint
		// refuses an endpoint with a fragment, credentials present or not.
		"crowdstrike base_url with a fragment": func() g.Guardrail {
			return external.New("check", map[string]interface{}{
				"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret",
				"base_url": "https://api.crowdstrike.com#synthetic",
			})
		},
		"lasso default endpoint with a fragment": func() g.Guardrail {
			return external.New("check", map[string]interface{}{
				"provider": "lasso", "api_key": "synthetic-key", "endpoint": "https://server.lasso.security/gateway/v3#synthetic",
			})
		},
		// A fragment is never sent, and the evaluation path joined after it
		// would land in it: refused at configuration.
		"futureagi base_url with a fragment": func() g.Guardrail {
			return fi.NewForOrg("check", map[string]interface{}{
				"eval_id": "15", "api_key": "synthetic-key", "secret_key": "synthetic-secret",
				"base_url": "https://synthetic-host.example.test#synthetic",
			}, false)
		},
		// The provider's own endpoint with a fragment is still the
		// provider's own endpoint, so its missing key is known at build.
		"external vendor endpoint with a fragment and no key": func() g.Guardrail {
			return external.New("check", map[string]interface{}{"provider": "lakera", "endpoint": "https://api.lakera.ai/v2/guard#synthetic"})
		},
	}
}

// Each real check known before any call never to run, as an org check,
// follows the gateway's misconfigured_action alone, whatever the org's
// fail_open: warn leaves it out, so the request is admitted, flagged and the
// check reported once as skipped; block refuses the request with the
// unavailable 503 before the provider is called and reports nothing.
func TestKnownAdapterMisconfigurationFollowsMisconfiguredActionOnly(t *testing.T) {
	for name, build := range knownMisconfiguredAdapters() {
		for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
			for _, failOpen := range []bool{true, false} {
				t.Run(fmt.Sprintf("%s/%s/fail_open=%v", name, action, failOpen), func(t *testing.T) {
					t.Setenv(unsetKeyVariable, "")
					logs := captureLogs(t)
					counter := &fakeCounter{}
					p := misconfiguredAdapterPlugin(t, build(), action, failOpen, counter)

					rc := acceptanceRC()
					defer rc.Release()
					result := p.ProcessRequest(context.Background(), rc)
					records := misconfiguredLogs(t, logs)
					if action == g.MisconfiguredBlock {
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("want the unavailable refusal, got %+v", result)
						}
						if len(records) != 0 || counter.count() != 0 {
							t.Fatalf("reported %d logs, %d counts; want none", len(records), counter.count())
						}
						return
					}
					if result.Action != pipeline.Continue {
						t.Fatalf("want the request admitted, got %+v", result)
					}
					if flag := rc.Metadata[g.MisconfiguredMetadataKey]; flag != "1" {
						t.Fatalf("misconfigured flag = %q, want 1", flag)
					}
					if len(records) != 1 || len(counter.calls) != 1 || counter.calls[0] != "agentcc_guardrail_misconfigured_total{reason=skipped}" {
						t.Fatalf("logs=%v counts=%v, want one skipped report", records, counter.calls)
					}
					if records[0]["guardrail"] != "check" {
						t.Fatalf("reported guardrail %v, want check", records[0]["guardrail"])
					}
				})
			}
		}
	}
}

// The same checks as static rules at the post stage: under block each is
// decided at the pre stage (the post stage keeps none, and the request is
// refused before the provider is called, so a stream never starts), in sync
// and async mode; under warn each is left out, counted before the post stage
// runs and flagged. fail_open plays no part.
func TestKnownMisconfiguredStaticPostRule(t *testing.T) {
	for name, build := range knownMisconfiguredAdapters() {
		for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
			for _, mode := range []string{"sync", "async"} {
				t.Run(name+"/"+action+"/"+mode, func(t *testing.T) {
					t.Setenv(unsetKeyVariable, "")
					registry := map[string]g.Guardrail{"check": build()}
					engine := g.NewEngine(config.GuardrailsConfig{
						Enabled:             true,
						FailOpen:            true,
						MisconfiguredAction: action,
						DefaultTimeout:      time.Second,
						Rules: []config.GuardrailRuleConfig{
							{Name: "check", Stage: "post", Mode: mode, Action: "block", Threshold: 0.5},
						},
					}, registry)
					p := g.NewPlugin(engine, registry, nil, nil, nil)
					if action == g.MisconfiguredBlock {
						if engine.PostCount() != 0 {
							t.Fatalf("post stage keeps %d rules, want the rule decided at the pre stage", engine.PostCount())
						}
						rc := acceptanceRC()
						defer rc.Release()
						result := p.ProcessRequest(context.Background(), rc)
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("want the unavailable refusal before the provider call, got %+v", result)
						}
						return
					}
					pending, result, flag := postStageOutcome(t, p)
					if pending != 1 {
						t.Fatalf("pending = %d before the post stage, want 1", pending)
					}
					if result.Action != pipeline.Continue || flag != "1" {
						t.Fatalf("result=%+v flag=%q, want admitted and flagged once", result, flag)
					}
				})
			}
		}
	}
}

// misconfiguredAdapterPlugin runs check as the organization's only check. The
// engine's fail_open is the opposite of the org's, so only the org's decides,
// while misconfigured_action comes from the gateway.
func misconfiguredAdapterPlugin(t *testing.T, check g.Guardrail, action string, failOpen bool, counter *fakeCounter) *g.GuardrailPlugin {
	t.Helper()
	raw := fmt.Sprintf(`{"fail_open":%v,"checks":{"check":{"enabled":true,"action":"block","confidence_threshold":0.5}}}`, failOpen)
	var gc tenant.GuardrailConfig
	if err := json.Unmarshal([]byte(raw), &gc); err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
	engine := g.NewEngine(config.GuardrailsConfig{
		FailOpen:            !failOpen,
		MisconfiguredAction: action,
		DefaultTimeout:      time.Second,
	}, nil)
	engine.SetMetrics(counter)
	return g.NewPlugin(engine, map[string]g.Guardrail{"check": check}, nil, nil, store)
}

// An adapter whose configured endpoint refuses it, run as an org check: under
// fail_open, block mode refuses it with the unavailable 503 and warn mode
// admits it with one log line and one count. An unavailable endpoint is still
// admitted under fail_open in either mode, unreported. Without fail_open every
// row is refused.
func TestAdapterMisconfigurationFollowsMisconfiguredAction(t *testing.T) {
	for _, ac := range misconfiguredAdapterCases() {
		for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
			for _, failOpen := range []bool{true, false} {
				c := failureCase{action: action, misconfigured: ac.misconfigured, failOpen: failOpen}
				t.Run(fmt.Sprintf("%s/%s/fail_open=%v", ac.name, action, failOpen), func(t *testing.T) {
					srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.URL.Path == refusingPath {
							w.WriteHeader(http.StatusUnauthorized)
							return
						}
						w.WriteHeader(http.StatusServiceUnavailable)
					}))
					defer srv.Close()
					logs := captureLogs(t)
					counter := &fakeCounter{}
					p := misconfiguredAdapterPlugin(t, ac.build(srv.URL), action, failOpen, counter)

					rc := acceptanceRC()
					defer rc.Release()
					result := p.ProcessRequest(context.Background(), rc)
					if c.wantBlock() {
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("want the unavailable refusal, got %+v", result)
						}
					} else if result.Action != pipeline.Continue {
						t.Fatalf("want the request admitted, got %+v", result)
					}
					assertReported(t, c, logs, counter, 1)
				})
			}
		}
	}
}

// An enabled org check that cannot be built (here an unknown name) follows
// misconfigured_action alone, whatever the org's fail_open: warn skips it, so
// the request is admitted, flagged and the check reported; block refuses the
// request with the unavailable 503 and reports nothing.
func TestUnbuildableOrgCheckIsSkippedAndReported(t *testing.T) {
	for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", action, failOpen), func(t *testing.T) {
				raw := fmt.Sprintf(`{"fail_open":%v,"checks":{"synthetic-unknown":{"enabled":true,"action":"block","confidence_threshold":0.5}}}`, failOpen)
				var gc tenant.GuardrailConfig
				if err := json.Unmarshal([]byte(raw), &gc); err != nil {
					t.Fatal(err)
				}
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
				counter := &fakeCounter{}
				engine := g.NewEngine(config.GuardrailsConfig{
					MisconfiguredAction: action,
					DefaultTimeout:      time.Second,
				}, nil)
				engine.SetMetrics(counter)
				p := g.NewPlugin(engine, map[string]g.Guardrail{}, nil, nil, store)
				logs := captureLogs(t)

				rc := acceptanceRC()
				defer rc.Release()
				result := p.ProcessRequest(context.Background(), rc)
				records := misconfiguredLogs(t, logs)
				if action == g.MisconfiguredBlock {
					if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
						t.Fatalf("want the unavailable refusal, got %+v", result)
					}
					if len(records) != 0 || counter.count() != 0 {
						t.Fatalf("reported %d logs, %d counts; want none", len(records), counter.count())
					}
					return
				}
				if result.Action != pipeline.Continue {
					t.Fatalf("want the request admitted, got %+v", result)
				}
				if flag := rc.Metadata[g.MisconfiguredMetadataKey]; flag != "1" {
					t.Fatalf("misconfigured flag = %q, want 1", flag)
				}
				if len(records) != 1 || counter.count() != 1 {
					t.Fatalf("reported %d logs, %d counts; want 1 of each", len(records), counter.count())
				}
				if records[0]["guardrail"] != "synthetic-unknown" {
					t.Fatalf("reported guardrail %v, want synthetic-unknown", records[0]["guardrail"])
				}
			})
		}
	}
}

// setSkippedOrgCheck stores an org config whose one enabled check, name, has
// no implementation; revision goes into the check's config.
func setSkippedOrgCheck(t *testing.T, store *tenant.Store, name, revision string) {
	t.Helper()
	raw := fmt.Sprintf(`{"fail_open":true,"checks":{%q:{"enabled":true,"action":"block","confidence_threshold":0.5,"config":{"revision":%q}}}}`, name, revision)
	var gc tenant.GuardrailConfig
	if err := json.Unmarshal([]byte(raw), &gc); err != nil {
		t.Fatal(err)
	}
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
}

// runBothStages sends one request through the pre and the post stage.
func runBothStages(t *testing.T, p *g.GuardrailPlugin) {
	t.Helper()
	rc := acceptanceRC()
	defer rc.Release()
	if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
		t.Fatalf("want the request admitted, got %+v", result)
	}
	rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"synthetic output"`)}}}}
	if result := p.ProcessResponse(context.Background(), rc); result.Action != pipeline.Continue {
		t.Fatalf("want the response admitted, got %+v", result)
	}
}

// A skipped org check (warn mode) is reported once per config revision: one
// request that runs both stages reports it once, a second request reports
// nothing, and a change to the check's config reports it again. The counter
// carries reason="skipped" only, never the name the organization chose.
func TestUnbuildableOrgCheckIsReportedOncePerConfigChange(t *testing.T) {
	store := tenant.NewStore()
	setSkippedOrgCheck(t, store, "synthetic-unknown", "a")
	counter := &fakeCounter{}
	engine := g.NewEngine(config.GuardrailsConfig{MisconfiguredAction: g.MisconfiguredWarn, DefaultTimeout: time.Second}, nil)
	engine.SetMetrics(counter)
	p := g.NewPlugin(engine, map[string]g.Guardrail{}, nil, nil, store)
	logs := captureLogs(t)

	want := func(step string, n int) {
		t.Helper()
		if records := misconfiguredLogs(t, logs); len(records) != n || counter.count() != n {
			t.Fatalf("%s: reported %d logs, %d counts; want %d of each", step, len(records), counter.count(), n)
		}
	}
	runBothStages(t, p)
	want("first request, both stages", 1)
	runBothStages(t, p)
	want("second request", 1)
	setSkippedOrgCheck(t, store, "synthetic-unknown", "b")
	runBothStages(t, p)
	want("after a config change", 2)
	runBothStages(t, p)
	want("request after the change", 2)

	for _, record := range misconfiguredLogs(t, logs) {
		if record["guardrail"] != "synthetic-unknown" || record["level"] != "ERROR" {
			t.Fatalf("unexpected record: %v", record)
		}
	}
	for _, labels := range counter.labels {
		if len(labels) != 1 || labels["reason"] != "skipped" {
			t.Fatalf("counter labels = %v, want reason=skipped only", labels)
		}
	}
}

// The name a skipped report logs is capped in length.
func TestUnbuildableOrgCheckLogCapsTheName(t *testing.T) {
	store := tenant.NewStore()
	setSkippedOrgCheck(t, store, strings.Repeat("n", 300), "a")
	p := g.NewPlugin(g.NewEngine(config.GuardrailsConfig{DefaultTimeout: time.Second}, nil), map[string]g.Guardrail{}, nil, nil, store)
	logs := captureLogs(t)
	runBothStages(t, p)
	records := misconfiguredLogs(t, logs)
	if len(records) != 1 {
		t.Fatalf("reported %d logs, want 1", len(records))
	}
	if name := fmt.Sprint(records[0]["guardrail"]); name != strings.Repeat("n", 128) {
		t.Fatalf("logged name has %d bytes, want the first 128", len(name))
	}
}
