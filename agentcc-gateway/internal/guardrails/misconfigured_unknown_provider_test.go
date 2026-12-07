package guardrails_test

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// unknownProviderCheck is an external check whose config names a provider the
// gateway has no adapter for.
func unknownProviderCheck(name string) g.Guardrail {
	return external.New(name, map[string]interface{}{"provider": "synthetic-unknown"})
}

// An external check says whether its provider is unknown; one with a known
// provider is never left out.
func TestExternalCheckReportsAnUnknownProvider(t *testing.T) {
	for provider, want := range map[string]bool{"synthetic-unknown": true, "lakera": false} {
		var check g.Guardrail = external.New("check", map[string]interface{}{"provider": provider})
		u, ok := check.(g.UnknownProviderCheck)
		if !ok || u.UnknownProvider() != want {
			t.Fatalf("provider %q: implements=%v, want UnknownProvider()=%v", provider, ok, want)
		}
	}
}

// setUnknownProviderOrgCheck stores an org config whose one enabled check,
// "check", is resolved from the registry; revision goes into the check's
// config, so a new revision is a config change.
func setUnknownProviderOrgCheck(t *testing.T, store *tenant.Store, failOpen bool, revision string) {
	t.Helper()
	raw := fmt.Sprintf(`{"fail_open":%v,"checks":{"check":{"enabled":true,"action":"block","confidence_threshold":0.5,"config":{"revision":%q}}}}`, failOpen, revision)
	var gc tenant.GuardrailConfig
	if err := json.Unmarshal([]byte(raw), &gc); err != nil {
		t.Fatal(err)
	}
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
}

// unknownProviderOrgPlugin runs the org's checks with "check" an external
// check whose provider is unknown. The engine's fail_open is the opposite of
// the org's, so neither can be what decides.
func unknownProviderOrgPlugin(store *tenant.Store, action string, engineFailOpen bool, counter *fakeCounter) *g.GuardrailPlugin {
	engine := g.NewEngine(config.GuardrailsConfig{
		FailOpen:            engineFailOpen,
		MisconfiguredAction: action,
		DefaultTimeout:      time.Second,
	}, nil)
	engine.SetMetrics(counter)
	return g.NewPlugin(engine, map[string]g.Guardrail{"check": unknownProviderCheck("check")}, nil, nil, store)
}

// assertUnknownProviderReported checks that a check named "check" was reported
// n times: a warning log line with the organization, the name and the reason
// (never more), and a count labelled reason="unknown_provider" only.
func assertUnknownProviderReported(t *testing.T, records []map[string]any, counter *fakeCounter, n int, orgID string) {
	t.Helper()
	if len(records) != n || counter.count() != n {
		t.Fatalf("reported %d logs, %d counts; want %d of each", len(records), counter.count(), n)
	}
	for _, record := range records {
		if record["level"] != "WARN" || record["guardrail"] != "check" || record["org_id"] != orgID ||
			record["reason"] != "guardrail misconfigured: unknown provider" {
			t.Fatalf("unexpected record: %v", record)
		}
	}
	for _, labels := range counter.labels {
		if len(labels) != 1 || labels["reason"] != "unknown_provider" {
			t.Fatalf("counter labels = %v, want reason=unknown_provider only", labels)
		}
	}
}

// requestOutcome sends one request through the plugin's pre stage and returns
// the result, the misconfigured flag the request carries and whether it was
// marked as triggered.
func requestOutcome(p *g.GuardrailPlugin) (pipeline.PluginResult, string, bool) {
	rc := acceptanceRC()
	defer rc.Release()
	result := p.ProcessRequest(context.Background(), rc)
	return result, rc.Metadata[g.MisconfiguredMetadataKey], rc.Flags.GuardrailTriggered
}

// An org check whose provider is unknown follows misconfigured_action alone,
// whatever the org's fail_open: warn admits every request, flags each one and
// reports the check once (log and count); block refuses every request with the
// unavailable 503 and reports nothing.
func TestOrgCheckWithUnknownProviderFollowsMisconfiguredActionOnly(t *testing.T) {
	for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", action, failOpen), func(t *testing.T) {
				logs := captureLogs(t)
				counter := &fakeCounter{}
				store := tenant.NewStore()
				setUnknownProviderOrgCheck(t, store, failOpen, "a")
				p := unknownProviderOrgPlugin(store, action, !failOpen, counter)

				for i := range 2 {
					result, flag, triggered := requestOutcome(p)
					if action == g.MisconfiguredBlock {
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("request %d: want the unavailable refusal, got %+v", i, result)
						}
						continue
					}
					if result.Action != pipeline.Continue {
						t.Fatalf("request %d: want the request admitted, got %+v", i, result)
					}
					if flag != "1" {
						t.Fatalf("request %d: misconfigured flag = %q, want 1", i, flag)
					}
					if triggered {
						t.Fatalf("request %d: marked as triggered", i)
					}
				}

				records := misconfiguredLogs(t, logs)
				if action == g.MisconfiguredBlock {
					if len(records) != 0 || counter.count() != 0 {
						t.Fatalf("reported %d logs, %d counts; want none", len(records), counter.count())
					}
					return
				}
				assertUnknownProviderReported(t, records, counter, 1, "synthetic-org")
			})
		}
	}
}

// In warn mode the check is reported once per config revision: one request
// through both stages reports it once, a second reports nothing, and a change
// to the check's config reports it again.
func TestUnknownProviderOrgCheckIsReportedOncePerConfigChange(t *testing.T) {
	logs := captureLogs(t)
	counter := &fakeCounter{}
	store := tenant.NewStore()
	setUnknownProviderOrgCheck(t, store, false, "a")
	p := unknownProviderOrgPlugin(store, g.MisconfiguredWarn, false, counter)

	want := func(step string, n int) {
		t.Helper()
		records := misconfiguredLogs(t, logs)
		if len(records) != n || counter.count() != n {
			t.Fatalf("after %s: reported %d logs, %d counts; want %d of each", step, len(records), counter.count(), n)
		}
		assertUnknownProviderReported(t, records, counter, n, "synthetic-org")
	}
	runBothStages(t, p)
	want("first request, both stages", 1)
	runBothStages(t, p)
	want("second request", 1)
	setUnknownProviderOrgCheck(t, store, false, "b")
	runBothStages(t, p)
	want("a config change", 2)
	runBothStages(t, p)
	want("a request after the change", 2)
}

// setUnknownProviderOrgCheckEnabled is setUnknownProviderOrgCheck with the
// check enabled or not, under an org without fail_open.
func setUnknownProviderOrgCheckEnabled(t *testing.T, store *tenant.Store, enabled bool, revision string) {
	t.Helper()
	raw := fmt.Sprintf(`{"fail_open":false,"checks":{"check":{"enabled":%v,"action":"block","confidence_threshold":0.5,"config":{"revision":%q}}}}`, enabled, revision)
	var gc tenant.GuardrailConfig
	if err := json.Unmarshal([]byte(raw), &gc); err != nil {
		t.Fatal(err)
	}
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
}

// Every change of the org's config reports the check again, including one
// that disables and re-enables it or reverts to an earlier config.
func TestUnknownProviderOrgCheckIsReportedAgainAfterReEnableOrRevert(t *testing.T) {
	logs := captureLogs(t)
	counter := &fakeCounter{}
	store := tenant.NewStore()
	p := unknownProviderOrgPlugin(store, g.MisconfiguredWarn, false, counter)

	want := func(step string, n int) {
		t.Helper()
		records := misconfiguredLogs(t, logs)
		if len(records) != n || counter.count() != n {
			t.Fatalf("after %s: reported %d logs, %d counts; want %d of each", step, len(records), counter.count(), n)
		}
		assertUnknownProviderReported(t, records, counter, n, "synthetic-org")
	}
	setUnknownProviderOrgCheckEnabled(t, store, true, "a")
	runBothStages(t, p)
	want("enabled", 1)
	setUnknownProviderOrgCheckEnabled(t, store, false, "a")
	runBothStages(t, p)
	want("disabled", 1)
	setUnknownProviderOrgCheckEnabled(t, store, true, "a")
	runBothStages(t, p)
	want("enabled again", 2)
	setUnknownProviderOrgCheckEnabled(t, store, true, "b")
	runBothStages(t, p)
	want("changed", 3)
	setUnknownProviderOrgCheckEnabled(t, store, true, "a")
	runBothStages(t, p)
	want("reverted", 4)
	runBothStages(t, p)
	want("a request after the revert", 4)
}

// A static rule whose provider is unknown does not hide the org's check of the
// same name (in warn mode the rule is left out and flagged). An org check with
// a config of its own is built from it and runs: here it refuses the request.
// One without a config falls back to the shared registry, gets the same
// unknown-provider check, and is left out and reported for the org.
func TestStaticUnknownProviderRuleDoesNotHideTheOrgCheck(t *testing.T) {
	newPlugin := func(t *testing.T, checkConfig string, counter *fakeCounter) (*g.GuardrailPlugin, *g.Engine) {
		t.Helper()
		raw := fmt.Sprintf(`{"fail_open":false,"checks":{"check":{"enabled":true,"action":"block","confidence_threshold":0.5%s}}}`, checkConfig)
		var gc tenant.GuardrailConfig
		if err := json.Unmarshal([]byte(raw), &gc); err != nil {
			t.Fatal(err)
		}
		store := tenant.NewStore()
		store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
		registry := map[string]g.Guardrail{"check": unknownProviderCheck("check")}
		engine := g.NewEngine(config.GuardrailsConfig{
			Enabled:             true,
			MisconfiguredAction: g.MisconfiguredWarn,
			DefaultTimeout:      time.Second,
			Rules: []config.GuardrailRuleConfig{
				{Name: "check", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
			},
		}, registry)
		engine.SetMetrics(counter)
		factory := func(name string, _ map[string]interface{}) g.Guardrail {
			return acceptanceCheck{name: name, fn: func(context.Context, *g.CheckInput) *g.CheckResult {
				return &g.CheckResult{Pass: false, Score: 1, Message: "synthetic refusal"}
			}}
		}
		return g.NewPlugin(engine, registry, factory, nil, store), engine
	}

	t.Run("org check with its own config runs", func(t *testing.T) {
		p, engine := newPlugin(t, `,"config":{"mode":"synthetic"}`, &fakeCounter{})
		if engine.HasRule("check") {
			t.Fatal("a static rule whose provider is unknown counts as a rule")
		}
		result, flag, _ := requestOutcome(p)
		if result.Error == nil || result.Error.Code != "content_blocked" {
			t.Fatalf("want the org check's refusal, got %+v", result)
		}
		if flag != "1" {
			t.Fatalf("misconfigured flag = %q, want 1 (the static rule)", flag)
		}
	})

	t.Run("org check without a config is reported", func(t *testing.T) {
		logs := captureLogs(t)
		counter := &fakeCounter{}
		p, _ := newPlugin(t, "", counter)
		result, flag, _ := requestOutcome(p)
		if result.Action != pipeline.Continue {
			t.Fatalf("want the request admitted, got %+v", result)
		}
		if flag != "2" {
			t.Fatalf("misconfigured flag = %q, want 2 (the static rule and the org check)", flag)
		}
		records := misconfiguredLogs(t, logs)
		if len(records) != 2 || counter.count() != 2 {
			t.Fatalf("reported %d logs, %d counts; want 2 of each", len(records), counter.count())
		}
		orgs := map[any]bool{}
		for _, record := range records {
			orgs[record["org_id"]] = true
		}
		if !orgs[""] || !orgs["synthetic-org"] {
			t.Fatalf("reported for orgs %v, want the gateway's rule and synthetic-org", orgs)
		}
	})
}

// An outage still follows fail_open: without it the request is refused, even
// in warn mode and next to a check whose provider is unknown.
func TestOutageWithoutFailOpenIsStillRefused(t *testing.T) {
	for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		t.Run(action, func(t *testing.T) {
			raw := `{"fail_open":false,"checks":{` +
				`"check":{"enabled":true,"action":"block","confidence_threshold":0.5},` +
				`"outage":{"enabled":true,"action":"block","confidence_threshold":0.5}}}`
			var gc tenant.GuardrailConfig
			if err := json.Unmarshal([]byte(raw), &gc); err != nil {
				t.Fatal(err)
			}
			store := tenant.NewStore()
			store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
			engine := g.NewEngine(config.GuardrailsConfig{FailOpen: true, MisconfiguredAction: action, DefaultTimeout: time.Second}, nil)
			outage := acceptanceCheck{name: "outage", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
				return outageResult()
			}}
			p := g.NewPlugin(engine, map[string]g.Guardrail{"check": unknownProviderCheck("check"), "outage": outage}, nil, nil, store)

			result, _, _ := requestOutcome(p)
			if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
				t.Fatalf("want the unavailable refusal, got %+v", result)
			}
			if action == g.MisconfiguredWarn && !strings.Contains(result.Error.Message, "outage") {
				t.Fatalf("refusal %q does not name the unavailable check", result.Error.Message)
			}
		})
	}
}

// A static rule whose provider is unknown follows the gateway's
// misconfigured_action alone, whatever its fail_open: warn admits every
// request, flags each one and reports the rule once; block refuses every
// request with the unavailable 503 and reports nothing.
func TestStaticRuleWithUnknownProviderFollowsMisconfiguredActionOnly(t *testing.T) {
	for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", action, failOpen), func(t *testing.T) {
				logs := captureLogs(t)
				counter := &fakeCounter{}
				engine := g.NewEngine(config.GuardrailsConfig{
					Enabled:             true,
					FailOpen:            failOpen,
					MisconfiguredAction: action,
					DefaultTimeout:      time.Second,
					Rules: []config.GuardrailRuleConfig{
						{Name: "check", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
					},
				}, map[string]g.Guardrail{"check": unknownProviderCheck("check")})
				engine.SetMetrics(counter)
				var gc tenant.GuardrailConfig
				if err := json.Unmarshal([]byte(`{"fail_open":false,"checks":{}}`), &gc); err != nil {
					t.Fatal(err)
				}
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
				p := g.NewPlugin(engine, map[string]g.Guardrail{}, nil, nil, store)

				for i := range 2 {
					result, flag, _ := requestOutcome(p)
					if action == g.MisconfiguredBlock {
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("request %d: want the unavailable refusal, got %+v", i, result)
						}
						continue
					}
					if result.Action != pipeline.Continue {
						t.Fatalf("request %d: want the request admitted, got %+v", i, result)
					}
					if flag != "1" {
						t.Fatalf("request %d: misconfigured flag = %q, want 1", i, flag)
					}
				}

				records := misconfiguredLogs(t, logs)
				if action == g.MisconfiguredBlock {
					if len(records) != 0 || counter.count() != 0 {
						t.Fatalf("reported %d logs, %d counts; want none", len(records), counter.count())
					}
					return
				}
				// A static rule is the gateway's, not an organization's.
				assertUnknownProviderReported(t, records, counter, 1, "")
			})
		}
	}
}
