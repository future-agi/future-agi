package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// misconfiguredSink records the misconfigured counter's increments as
// name{label=value,...}, labels sorted.
type misconfiguredSink struct {
	mu    sync.Mutex
	calls []string
}

func (s *misconfiguredSink) CounterInc(name, _ string, labels map[string]string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	pairs := make([]string, 0, len(labels))
	for k, v := range labels {
		pairs = append(pairs, k+"="+v)
	}
	sort.Strings(pairs)
	s.calls = append(s.calls, name+"{"+strings.Join(pairs, ",")+"}")
}

func (s *misconfiguredSink) snapshot() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.calls...)
}

// misconfiguredRecords captures slog's default output for the test and
// returns a function that lists the guardrail named in each
// guardrail_misconfigured record.
func misconfiguredRecords(t *testing.T) func() []string {
	t.Helper()
	var mu sync.Mutex
	var buf bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&lockedWriter{mu: &mu, w: &buf}, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return func() []string {
		mu.Lock()
		defer mu.Unlock()
		var names []string
		for _, line := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
			var record map[string]any
			if line == "" || json.Unmarshal([]byte(line), &record) != nil {
				continue
			}
			if record["msg"] == "guardrail_misconfigured" {
				names = append(names, fmt.Sprint(record["guardrail"]))
			}
		}
		return names
	}
}

type lockedWriter struct {
	mu *sync.Mutex
	w  *bytes.Buffer
}

func (l *lockedWriter) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.w.Write(p)
}

// misconfiguredKeyCase is a selected-key check that can never run as
// configured, with the registry it resolves against.
type misconfiguredKeyCase struct {
	name     string
	registry map[string]Guardrail
	check    *tenant.GuardrailCheck
}

func blockingKeyCheck() *tenant.GuardrailCheck {
	return &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: .5}
}

func misconfiguredKeyCases() map[string]func() misconfiguredKeyCase {
	return map[string]func() misconfiguredKeyCase{
		"config does not decode": func() misconfiguredKeyCase {
			check := blockingKeyCheck()
			check.ConfigurationError = "synthetic decode failure"
			return misconfiguredKeyCase{"keyword-blocklist", map[string]Guardrail{
				"keyword-blocklist": &runtimeAdmissionCheck{name: "keyword-blocklist", stage: StagePre},
			}, check}
		},
		"implementation has no usable stage": func() misconfiguredKeyCase {
			return misconfiguredKeyCase{"synthetic-stageless-check", map[string]Guardrail{
				"synthetic-stageless-check": &runtimeAdmissionCheck{name: "synthetic-stageless-check", stage: Stage(7)},
			}, blockingKeyCheck()}
		},
		"config the check rejects": func() misconfiguredKeyCase {
			return misconfiguredKeyCase{"keyword-blocklist", map[string]Guardrail{
				"keyword-blocklist": &config1602Check{
					runtimeAdmissionCheck: runtimeAdmissionCheck{name: "keyword-blocklist", stage: StagePre},
					configErr:             errors.New("synthetic invalid config"),
				},
			}, blockingKeyCheck()}
		},
		"threshold the check rejects": func() misconfiguredKeyCase {
			return misconfiguredKeyCase{"content-moderation", map[string]Guardrail{
				"content-moderation": &config1602Check{
					runtimeAdmissionCheck: runtimeAdmissionCheck{name: "content-moderation", stage: StagePre},
					thresholdErr:          errors.New("synthetic unreachable threshold"),
				},
			}, blockingKeyCheck()}
		},
		"threshold out of range": func() misconfiguredKeyCase {
			check := blockingKeyCheck()
			check.ConfidenceThreshold = 1.5
			return misconfiguredKeyCase{"synthetic-threshold-check", map[string]Guardrail{
				"synthetic-threshold-check": &runtimeAdmissionCheck{name: "synthetic-threshold-check", stage: StagePre},
			}, check}
		},
	}
}

func misconfiguredKeyPlugin(action, mode string, failOpen bool, c misconfiguredKeyCase, sink CounterSink) *GuardrailPlugin {
	policy := &tenant.KeyGuardrailPolicy{
		ID: "synthetic-policy", Name: "synthetic", Mode: mode, KeyIDs: []string{"key-a"},
		Checks: map[string]*tenant.GuardrailCheck{c.name: c.check},
	}
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
		FailOpen: failOpen, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy},
	}})
	engine := NewEngine(config.GuardrailsConfig{MisconfiguredAction: action}, nil)
	engine.SetMetrics(sink)
	return NewPlugin(engine, c.registry, nil, nil, store)
}

func runMisconfiguredKeyRequest(p *GuardrailPlugin) pipeline.PluginResult {
	rc := keyTestContext("key-a")
	defer rc.Release()
	rc.Request.Messages[0].Content = json.RawMessage(`"Please describe the weather."`)
	completeKeyTestContext(rc)
	return p.ProcessRequest(context.Background(), rc)
}

// A selected-key Enforce Block check that can never run as configured (its
// config does not decode, it has no usable stage, or the check rejects its
// config or threshold) follows misconfigured_action alone, whatever fail_open
// says, as one that cannot be built does (see
// TestKeyPolicyCheckThatCannotRunFollowsMisconfiguredActionOnly): block
// refuses it with the unavailable 503 and reports nothing; warn leaves it
// out, flags the request and reports it once with reason="skipped".
func TestKeyPolicyMisconfiguredCheckFollowsMisconfiguredAction(t *testing.T) {
	for caseName, build := range misconfiguredKeyCases() {
		for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
			for _, failOpen := range []bool{true, false} {
				t.Run(fmt.Sprintf("%s/%s/fail_open=%v", caseName, action, failOpen), func(t *testing.T) {
					records := misconfiguredRecords(t)
					sink := &misconfiguredSink{}
					c := build()
					result, flag, _ := keyPolicyFlaggedRequest(misconfiguredKeyPlugin(action, "enforce", failOpen, c, sink))

					if action == MisconfiguredBlock {
						if result.Error == nil || result.Error.Code != "guardrail_unavailable" || result.Error.Status != 503 {
							t.Fatalf("want the unavailable refusal, got %+v", result)
						}
						if names := records(); len(names) != 0 || len(sink.snapshot()) != 0 {
							t.Fatalf("block mode reported logs=%v counts=%v, want none", names, sink.snapshot())
						}
						return
					}
					if result.Action != pipeline.Continue || flag != "1" {
						t.Fatalf("want the request admitted and flagged once, got %+v flag=%q", result, flag)
					}
					names := records()
					if len(names) != 1 || names[0] != c.name || len(sink.snapshot()) != 1 {
						t.Fatalf("logs=%v counts=%v, want one of each for %q", names, sink.snapshot(), c.name)
					}
					// The counter carries a reason only; the name is in the log.
					if call := sink.snapshot()[0]; call != misconfiguredCounter+"{reason="+skippedReason+"}" {
						t.Fatalf("unexpected counter call %q", call)
					}
				})
			}
		}
	}
}

// A real outage on a selected-key Enforce Block check is still admitted by
// fail_open in block mode, and is not reported as a misconfiguration.
func TestKeyPolicyOutageStaysAdmittedUnderFailOpen(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		t.Run(action, func(t *testing.T) {
			records := misconfiguredRecords(t)
			sink := &misconfiguredSink{}
			c := misconfiguredKeyCase{"synthetic-outage-check", map[string]Guardrail{
				"synthetic-outage-check": &mockGuardrail{
					name: "synthetic-outage-check", stage: StagePre,
					result: ExecutionFailure("synthetic provider unavailable"),
				},
			}, blockingKeyCheck()}
			result := runMisconfiguredKeyRequest(misconfiguredKeyPlugin(action, "enforce", true, c, sink))
			if result.Action != pipeline.Continue {
				t.Fatalf("an outage under fail_open was refused: %+v", result)
			}
			if names := records(); len(names) != 0 || len(sink.snapshot()) != 0 {
				t.Fatalf("an outage was reported as misconfigured: logs=%v counts=%v", names, sink.snapshot())
			}
		})
	}
}

// A monitor policy admits a misconfigured check in either misconfigured_action
// and reports it with the same log line and counter, block mode included.
func TestMonitorPolicyReportsAMisconfiguredCheckInEitherMode(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", action, failOpen), func(t *testing.T) {
				records := misconfiguredRecords(t)
				sink := &misconfiguredSink{}
				c := misconfiguredKeyCase{"synthetic-misconfigured-check", map[string]Guardrail{
					"synthetic-misconfigured-check": &mockGuardrail{
						name: "synthetic-misconfigured-check", stage: StagePre,
						result: ConfigurationFailure("synthetic check: missing eval_id"),
					},
				}, blockingKeyCheck()}
				result := runMisconfiguredKeyRequest(misconfiguredKeyPlugin(action, "monitor", failOpen, c, sink))
				if result.Action != pipeline.Continue {
					t.Fatalf("a monitor policy refused the request: %+v", result)
				}
				names := records()
				if len(names) != 1 || names[0] != c.name || len(sink.snapshot()) != 1 {
					t.Fatalf("logs=%v counts=%v, want one of each for %q", names, sink.snapshot(), c.name)
				}
			})
		}
	}
}

// A misconfigured selected-key Enforce check whose action is warn or log lets
// the request through in every mode, and is reported once in every mode:
// block mode and fail_open=false refuse it, yet must not hide it.
func TestKeyPolicyNonBlockingMisconfiguredCheckIsReported(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			for _, checkAction := range []string{"warn", "log"} {
				t.Run(fmt.Sprintf("%s/fail_open=%v/action=%s", action, failOpen, checkAction), func(t *testing.T) {
					records := misconfiguredRecords(t)
					sink := &misconfiguredSink{}
					check := blockingKeyCheck()
					check.Action = checkAction
					c := misconfiguredKeyCase{"synthetic-misconfigured-check", map[string]Guardrail{
						"synthetic-misconfigured-check": &mockGuardrail{
							name: "synthetic-misconfigured-check", stage: StagePre,
							result: ConfigurationFailure("synthetic check: missing eval_id"),
						},
					}, check}
					result := runMisconfiguredKeyRequest(misconfiguredKeyPlugin(action, "enforce", failOpen, c, sink))
					if result.Action != pipeline.Continue {
						t.Fatalf("a check whose action does not block refused the request: %+v", result)
					}
					names := records()
					if len(names) != 1 || names[0] != c.name || len(sink.snapshot()) != 1 {
						t.Fatalf("logs=%v counts=%v, want one of each for %q", names, sink.snapshot(), c.name)
					}
				})
			}
		}
	}
}

// The misconfigured counter counts each admitted check once, whatever the
// mode: the monitor report and the warn report never both fire.
func TestMonitorReportIsNotDoubledInWarnMode(t *testing.T) {
	engine := NewEngine(config.GuardrailsConfig{MisconfiguredAction: MisconfiguredWarn}, nil)
	sink := &misconfiguredSink{}
	engine.SetMetrics(sink)
	p := NewPlugin(engine, nil, nil, nil, nil)
	check := orgCheck{name: "check", check: blockingKeyCheck(), g: &mockGuardrail{
		name: "check", stage: StagePre, result: ConfigurationFailure("synthetic check: missing eval_id"),
	}}
	input := &CheckInput{Request: &models.ChatCompletionRequest{Model: "gpt-4o"}, Metadata: map[string]string{}}

	outcomes := p.simulateKeyPolicy(context.Background(), []orgCheck{check}, input, engine.DefaultTimeout(), true)

	if !outcomes[0].FailureAdmitted || len(sink.snapshot()) != 1 {
		t.Fatalf("admitted=%v counts=%v, want admitted and counted once", outcomes[0].FailureAdmitted, sink.snapshot())
	}
}

// unknownProviderStub is a check whose config names a provider the gateway
// has no implementation for (as external.ExternalGuardrail with no adapter).
type unknownProviderStub struct{ name string }

func (s unknownProviderStub) Name() string        { return s.name }
func (unknownProviderStub) Stage() Stage          { return StagePre }
func (unknownProviderStub) UnknownProvider() bool { return true }
func (unknownProviderStub) Check(context.Context, *CheckInput) *CheckResult {
	return ConfigurationFailure("synthetic check: no adapter configured")
}

// keyPolicyFlaggedRequest sends one request through p's pre stage and returns
// the result, the misconfigured flag it carries and whether its inspection
// decision lets content out.
func keyPolicyFlaggedRequest(p *GuardrailPlugin) (pipeline.PluginResult, string, bool) {
	rc := keyTestContext("key-a")
	defer rc.Release()
	rc.Request.Messages[0].Content = json.RawMessage(`"Please describe the weather."`)
	completeKeyTestContext(rc)
	result := p.ProcessRequest(context.Background(), rc)
	return result, rc.Metadata[MisconfiguredMetadataKey], rc.Inspection.ReleaseError() == nil
}

// A selected key's Enforce check that cannot be built (its name has no
// implementation) or names an unknown provider is decided as the org path
// decides one, by misconfigured_action alone, whatever fail_open says: warn
// admits every request, flags each one and reports the check once per
// revision of the org's config (reason "skipped" or "unknown_provider");
// block refuses every request with the unavailable 503 and reports nothing.
func TestKeyPolicyCheckThatCannotRunFollowsMisconfiguredActionOnly(t *testing.T) {
	cases := map[string]struct {
		c      misconfiguredKeyCase
		reason string
	}{
		"name has no implementation": {
			misconfiguredKeyCase{"synthetic-unknown-check", nil, blockingKeyCheck()},
			skippedReason,
		},
		"provider is unknown": {
			misconfiguredKeyCase{"synthetic-provider-check", map[string]Guardrail{
				"synthetic-provider-check": unknownProviderStub{name: "synthetic-provider-check"},
			}, blockingKeyCheck()},
			unknownProviderReason,
		},
	}
	for caseName, tc := range cases {
		for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
			for _, failOpen := range []bool{true, false} {
				for _, mode := range []string{"sequential", "parallel"} {
					t.Run(fmt.Sprintf("%s/%s/fail_open=%v/%s", caseName, action, failOpen, mode), func(t *testing.T) {
						records := misconfiguredRecords(t)
						sink := &misconfiguredSink{}
						p := misconfiguredKeyPlugin(action, "enforce", failOpen, tc.c, sink)
						org := p.tenantStore.Get("org")
						org.Guardrails.PipelineMode = mode

						for i := range 2 {
							result, flag, releasable := keyPolicyFlaggedRequest(p)
							if action == MisconfiguredBlock {
								if result.Error == nil || result.Error.Code != "guardrail_unavailable" || result.Error.Status != 503 {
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
							if !releasable {
								t.Fatalf("request %d: the left-out check held the response", i)
							}
						}

						names, calls := records(), sink.snapshot()
						if action == MisconfiguredBlock {
							if len(names) != 0 || len(calls) != 0 {
								t.Fatalf("block mode reported logs=%v counts=%v, want none", names, calls)
							}
							return
						}
						if len(names) != 1 || names[0] != tc.c.name || len(calls) != 1 {
							t.Fatalf("logs=%v counts=%v, want one of each for %q", names, calls, tc.c.name)
						}
						if calls[0] != misconfiguredCounter+"{reason="+tc.reason+"}" {
							t.Fatalf("counter call %q, want reason=%s only", calls[0], tc.reason)
						}
					})
				}
			}
		}
	}
}

// A key policy's left-out check is remembered apart from an org check of the
// same name: each is reported once.
func TestKeyPolicyLeftOutCheckIsReportedApartFromTheOrgCheck(t *testing.T) {
	records := misconfiguredRecords(t)
	sink := &misconfiguredSink{}
	c := misconfiguredKeyCase{"synthetic-unknown-check", nil, blockingKeyCheck()}
	p := misconfiguredKeyPlugin(MisconfiguredWarn, "enforce", false, c, sink)
	org := p.tenantStore.Get("org")
	org.Guardrails.Checks = map[string]*tenant.GuardrailCheck{c.name: blockingKeyCheck()}

	result, flag, _ := keyPolicyFlaggedRequest(p)
	if result.Action != pipeline.Continue || flag != "2" {
		t.Fatalf("result=%+v flag=%q, want admitted with both checks flagged", result, flag)
	}
	if names := records(); len(names) != 2 || len(sink.snapshot()) != 2 {
		t.Fatalf("logs=%v counts=%v, want two of each", names, sink.snapshot())
	}
}
