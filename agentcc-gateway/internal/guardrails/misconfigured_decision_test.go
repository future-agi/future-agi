package guardrails

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// misconfiguredRun is one pipeline mode under one misconfigured_action.
type misconfiguredRun struct{ pipelineMode, misconfigured string }

// misconfiguredRuns lists each pipeline mode under each misconfigured_action.
func misconfiguredRuns() []misconfiguredRun {
	var runs []misconfiguredRun
	for _, pipelineMode := range []string{"parallel", "sequential"} {
		for _, misconfigured := range []string{MisconfiguredWarn, MisconfiguredBlock} {
			runs = append(runs, misconfiguredRun{pipelineMode, misconfigured})
		}
	}
	return runs
}

// An org check that can never run (one that cannot be built, one whose
// provider is unknown) is decided by misconfigured_action alone even when
// every check's deadline has passed before it could answer: block refuses
// the request with the unavailable 503 (fail_open must not admit it as an
// outage); warn leaves both out and flags the request.
func TestOrgCheckThatCannotRunIsDecidedPastItsDeadline(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		for _, mode := range []string{"sequential", "parallel"} {
			t.Run(action+"/"+mode, func(t *testing.T) {
				store := tenant.NewStore()
				store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
					FailOpen: true, PipelineMode: mode,
					Checks: map[string]*tenant.GuardrailCheck{
						"synthetic-unbuildable": {Enabled: true, Action: "block"},
						"synthetic-provider":    {Enabled: true, Action: "block"},
					},
				}})
				registry := map[string]Guardrail{"synthetic-provider": unknownProviderStub{name: "synthetic-provider"}}
				p := NewPlugin(NewEngine(config.GuardrailsConfig{MisconfiguredAction: action}, nil), registry, nil, nil, store)
				// Every check's deadline passes before it can answer.
				p.defaultTimeout = time.Nanosecond
				rc := keyTestContext("key-a")
				defer rc.Release()
				result := p.ProcessRequest(context.Background(), rc)
				if action == MisconfiguredBlock {
					if result.Error == nil || result.Error.Code != "guardrail_unavailable" || result.Error.Status != 503 {
						t.Fatalf("want the unavailable refusal, got %+v", result)
					}
					return
				}
				if result.Action != pipeline.Continue || rc.Metadata[MisconfiguredMetadataKey] != "2" {
					t.Fatalf("result=%+v flag=%q, want admitted with both checks flagged", result, rc.Metadata[MisconfiguredMetadataKey])
				}
			})
		}
	}
}

// A configuration failure the check returned stands when the deadline passed
// as it returned; a missing or ordinary result past the deadline is a timeout.
func TestTimedOutKeepsAConfigurationFailure(t *testing.T) {
	for _, tc := range []struct {
		name     string
		ctxErr   error
		received bool
		err      error
		want     bool
	}{
		{"answered in time", nil, true, nil, false},
		{"no answer", context.DeadlineExceeded, false, nil, true},
		{"pass past the deadline", context.DeadlineExceeded, true, nil, true},
		{"outage past the deadline", context.DeadlineExceeded, true, ExecutionFailure("synthetic outage").Err, true},
		{"configuration failure past the deadline", context.DeadlineExceeded, true, ConfigurationFailure("synthetic missing credential").Err, false},
	} {
		if got := timedOut(tc.ctxErr, tc.received, tc.err); got != tc.want {
			t.Errorf("%s: timedOut=%v, want %v", tc.name, got, tc.want)
		}
	}
}

// credentialStub is an external check calling its provider's own service
// without a credential it needs: every check fails as misconfigured.
type credentialStub struct{ name string }

func (s credentialStub) Name() string          { return s.name }
func (credentialStub) Stage() Stage            { return StagePre }
func (credentialStub) MissingCredential() bool { return true }
func (credentialStub) Check(context.Context, *CheckInput) *CheckResult {
	return ConfigurationFailure("synthetic check: missing required credential")
}

// An async static rule missing a credential its provider needs is decided
// before it runs, like any other check known never to run: under block a
// blocking one refuses the request; under warn it is left out and the request
// is flagged.
func TestAsyncRuleMissingACredentialIsDecidedUnderBlock(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		t.Run(action, func(t *testing.T) {
			registry := map[string]Guardrail{"check": credentialStub{name: "check"}}
			engine := NewEngine(config.GuardrailsConfig{
				FailOpen: true, MisconfiguredAction: action, DefaultTimeout: time.Second,
				Rules: []config.GuardrailRuleConfig{{Name: "check", Stage: "pre", Mode: "async", Action: "block", Threshold: 0.5}},
			}, registry)
			rc := acceptanceStyleContext()
			defer rc.Release()
			result := NewPlugin(engine, registry, nil, nil, nil).ProcessRequest(context.Background(), rc)
			if action == MisconfiguredBlock {
				if result.Error == nil || result.Error.Code != "guardrail_unavailable" {
					t.Fatalf("want the unavailable refusal, got %+v", result)
				}
				return
			}
			if result.Action != pipeline.Continue || rc.Metadata[MisconfiguredMetadataKey] != "1" {
				t.Fatalf("result=%+v flag=%q, want the rule left out and flagged", result, rc.Metadata[MisconfiguredMetadataKey])
			}
		})
	}
}

// stalledCheck answers only once release is closed, whatever its deadline: a
// check still running when its deadline passes. missingCredential marks it as
// one missing a credential its provider needs, known before any call; result
// is what it answers; calls counts its Check calls.
type stalledCheck struct {
	name              string
	missingCredential bool
	result            *CheckResult
	release           chan struct{}
	calls             *atomic.Int32
}

func (s stalledCheck) Name() string            { return s.name }
func (stalledCheck) Stage() Stage              { return StagePre }
func (s stalledCheck) MissingCredential() bool { return s.missingCredential }
func (s stalledCheck) Check(context.Context, *CheckInput) *CheckResult {
	s.calls.Add(1)
	<-s.release
	return s.result
}

// newStalledCheck is a stalledCheck named "check", released when the test
// ends. One missing a credential answers a configuration failure; any other
// answers an outage.
func newStalledCheck(t *testing.T, missingCredential bool) stalledCheck {
	t.Helper()
	release := make(chan struct{})
	t.Cleanup(func() { close(release) })
	result := ExecutionFailure("synthetic outage")
	if missingCredential {
		result = ConfigurationFailure("synthetic check: missing required credential")
	}
	return stalledCheck{name: "check", missingCredential: missingCredential, result: result, release: release, calls: &atomic.Int32{}}
}

// passingCheck passes every request.
type passingCheck struct{ name string }

func (c passingCheck) Name() string { return c.name }
func (passingCheck) Stage() Stage   { return StagePre }
func (passingCheck) Check(context.Context, *CheckInput) *CheckResult {
	return &CheckResult{Pass: true}
}

// A check known before any call never to run (here one missing a credential
// its provider needs) is decided before any goroutine or deadline starts, so
// a deadline that passes before it answers cannot turn it into an outage that
// fail_open admits: under block it is refused and never called, as a static
// rule, as an org check in either pipeline mode and as a key policy's Enforce
// check. A runtime outage past its deadline is still admitted by fail_open.
func TestKnownMisconfigurationIsDecidedBeforeItsDeadline(t *testing.T) {
	paths := map[string]func(check Guardrail) pipeline.PluginResult{
		"static rule": func(check Guardrail) pipeline.PluginResult {
			registry := map[string]Guardrail{"check": check}
			engine := NewEngine(config.GuardrailsConfig{
				FailOpen: true, MisconfiguredAction: MisconfiguredBlock, DefaultTimeout: time.Second,
				Rules: []config.GuardrailRuleConfig{{Name: "check", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5, Timeout: 10 * time.Millisecond}},
			}, registry)
			rc := acceptanceStyleContext()
			defer rc.Release()
			return NewPlugin(engine, registry, nil, nil, nil).ProcessRequest(context.Background(), rc)
		},
	}
	for _, mode := range []string{"sequential", "parallel"} {
		paths["org check/"+mode] = func(check Guardrail) pipeline.PluginResult {
			store := tenant.NewStore()
			store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
				FailOpen: true, PipelineMode: mode,
				Checks: map[string]*tenant.GuardrailCheck{
					"check": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
					"other": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
				},
			}})
			registry := map[string]Guardrail{"check": check, "other": passingCheck{name: "other"}}
			p := NewPlugin(NewEngine(config.GuardrailsConfig{MisconfiguredAction: MisconfiguredBlock}, nil), registry, nil, nil, store)
			p.defaultTimeout = 10 * time.Millisecond
			rc := acceptanceStyleContext()
			defer rc.Release()
			return p.ProcessRequest(context.Background(), rc)
		}
	}
	paths["key policy"] = func(check Guardrail) pipeline.PluginResult {
		c := misconfiguredKeyCase{"check", map[string]Guardrail{"check": check}, blockingKeyCheck()}
		p := misconfiguredKeyPlugin(MisconfiguredBlock, "enforce", true, c, nil)
		p.defaultTimeout = 10 * time.Millisecond
		return runMisconfiguredKeyRequest(p)
	}
	for name, run := range paths {
		t.Run(name+"/missing credential", func(t *testing.T) {
			check := newStalledCheck(t, true)
			result := run(check)
			if result.Error == nil || result.Error.Code != "guardrail_unavailable" || result.Error.Status != 503 {
				t.Fatalf("want the unavailable refusal, got %+v", result)
			}
			if n := check.calls.Load(); n != 0 {
				t.Fatalf("the check was called %d times, want it decided before any call", n)
			}
		})
		t.Run(name+"/outage", func(t *testing.T) {
			result := run(newStalledCheck(t, false))
			if result.Action != pipeline.Continue {
				t.Fatalf("fail_open did not admit an outage past its deadline: %+v", result)
			}
		})
	}
}

// acceptanceStyleContext is a chat request of one organization with text.
func acceptanceStyleContext() *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Metadata["org_id"] = "synthetic-org"
	rc.Request = &models.ChatCompletionRequest{Model: "synthetic-model", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"synthetic text"`)}}}
	return rc
}

// An org check whose implementation has no usable stage can never run:
// warn leaves it out and flags the request, block refuses it.
func TestOrgCheckWithNoUsableStageFollowsMisconfiguredAction(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		t.Run(action, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
				"synthetic-stageless": {Enabled: true, Action: "block"},
			}}})
			registry := map[string]Guardrail{"synthetic-stageless": &runtimeAdmissionCheck{name: "synthetic-stageless", stage: Stage(7)}}
			p := NewPlugin(NewEngine(config.GuardrailsConfig{MisconfiguredAction: action}, nil), registry, nil, nil, store)
			rc := acceptanceStyleContext()
			defer rc.Release()
			result := p.ProcessRequest(context.Background(), rc)
			if action == MisconfiguredBlock {
				if result.Error == nil || result.Error.Code != "guardrail_unavailable" {
					t.Fatalf("want the unavailable refusal, got %+v", result)
				}
				return
			}
			if result.Action != pipeline.Continue || rc.Metadata[MisconfiguredMetadataKey] != "1" {
				t.Fatalf("result=%+v flag=%q, want admitted and flagged", result, rc.Metadata[MisconfiguredMetadataKey])
			}
		})
	}
}

// A request that resolved its key policy before a config change reports its
// left-out check under the revision it read, never the newer one: the first
// request at the newer revision, where the same check now names an unknown
// provider, still reports that.
func TestKeyPolicyLateRequestReportsUnderItsOwnRevision(t *testing.T) {
	records := misconfiguredRecords(t)
	sink := &misconfiguredSink{}
	policy := func(cfg map[string]interface{}) *tenant.OrgConfig {
		return &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{
			ID: "synthetic-policy", Name: "synthetic", Mode: "enforce", KeyIDs: []string{"key-a"},
			Checks: map[string]*tenant.GuardrailCheck{"synthetic-check": {Enabled: true, Action: "block", Config: cfg}},
		}}}}
	}
	store := tenant.NewStore()
	store.Set("org", policy(map[string]interface{}{"synthetic": "value"}))
	engine := NewEngine(config.GuardrailsConfig{}, nil)
	engine.SetMetrics(sink)
	factory := func(name string, cfg map[string]interface{}) Guardrail {
		if _, ok := cfg["provider"]; ok {
			return unknownProviderStub{name: name}
		}
		return nil
	}
	p := NewPlugin(engine, map[string]Guardrail{}, factory, nil, store)

	late := keyTestContext("key-a")
	defer late.Release()
	ctx := p.withResolvedKeyPolicies(context.Background(), late)
	store.Set("org", policy(map[string]interface{}{"provider": "synthetic-unknown"}))
	if result := p.ProcessRequest(ctx, late); result.Action != pipeline.Continue {
		t.Fatalf("late request: %+v", result)
	}
	next := keyTestContext("key-a")
	defer next.Release()
	if result := p.ProcessRequest(context.Background(), next); result.Action != pipeline.Continue {
		t.Fatalf("next request: %+v", result)
	}

	want := misconfiguredCounter + "{reason=" + skippedReason + "}," + misconfiguredCounter + "{reason=" + unknownProviderReason + "}"
	if got := strings.Join(sink.snapshot(), ","); got != want {
		t.Fatalf("counts %s, want %s", got, want)
	}
	if names := records(); len(names) != 2 {
		t.Fatalf("logs=%v, want one per revision", names)
	}
}

// A left-out key-policy check is counted once per request, however many
// times the request passes admission: a request whose receipt is incomplete
// (a chat request with tools) is admitted again before its stream opens.
func TestKeyPolicyLeftOutCheckIsCountedOncePerRequest(t *testing.T) {
	c := misconfiguredKeyCase{"synthetic-unknown-check", nil, blockingKeyCheck()}
	p := misconfiguredKeyPlugin(MisconfiguredWarn, "enforce", false, c, &misconfiguredSink{})
	rc := keyTestContext("key-a")
	defer rc.Release()
	rc.Inspection = models.NewInspectionState(models.InspectionContract{Operation: "test.chat-with-tools", Input: models.InspectionSupported, Output: models.InspectionSupported})
	rc.Inspection.BindPrincipal("org", "key-a")
	if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
		t.Fatalf("request: %+v", result)
	}
	for i := range 2 {
		if err := p.AdmitSelectedRequest(context.Background(), rc); err != nil {
			t.Fatalf("re-admission %d: %v", i, err)
		}
	}
	if flag := rc.Metadata[MisconfiguredMetadataKey]; flag != "1" {
		t.Fatalf("misconfigured flag = %q, want 1", flag)
	}
}

// A stored read admitted by preflight alone (no check stage runs after it)
// still reports and flags the key's left-out check.
func TestStoredReadReportsALeftOutCheckAtAdmission(t *testing.T) {
	records := misconfiguredRecords(t)
	sink := &misconfiguredSink{}
	c := misconfiguredKeyCase{"synthetic-unknown-check", nil, blockingKeyCheck()}
	p := misconfiguredKeyPlugin(MisconfiguredWarn, "enforce", false, c, sink)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "inspection_admission"
	rc.Inspection = models.NewInspectionState(models.InspectionContract{Operation: "responses.get"})
	rc.Inspection.BindPrincipal("org", "key-a")
	rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "org", "key-a"
	if err := p.AdmitSelectedOperation(context.Background(), rc); err != nil {
		t.Fatalf("preflight refused the read: %v", err)
	}
	if rc.Metadata[MisconfiguredMetadataKey] != "1" || len(records()) != 1 || len(sink.snapshot()) != 1 {
		t.Fatalf("flag=%q logs=%v counts=%v, want the check reported and flagged", rc.Metadata[MisconfiguredMetadataKey], records(), sink.snapshot())
	}
}

// The skip memory under concurrent requests of advancing revisions reports a
// check at most once per revision, and an older revision never rolls it back.
func TestSkipMemoryUnderConcurrentRevisions(t *testing.T) {
	m := newMisconfiguredPolicy(MisconfiguredWarn)
	const revisions, workers = 50, 8
	var reported [revisions + 1]atomic.Int32
	var wg sync.WaitGroup
	for range workers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for r := 1; r <= revisions; r++ {
				if m.firstSkip("org", "check", uint64(r)) {
					reported[r].Add(1)
				}
			}
		}()
	}
	wg.Wait()
	for r := 1; r <= revisions; r++ {
		if n := reported[r].Load(); n > 1 {
			t.Fatalf("revision %d reported %d times", r, n)
		}
	}
	if m.firstSkip("org", "check", 1) || m.firstSkip("org", "check", revisions) {
		t.Fatal("an older revision, or the newest one again, was reported")
	}
}

// Without a guardrail plugin, the speech handler's stand-in plugin has
// nothing to build a check with. That says nothing about the check's config:
// a blocking org or key-policy check refuses the session in either
// misconfigured_action, unflagged.
func TestRealtimeWithoutAPluginRefusesABlockingCheck(t *testing.T) {
	for _, source := range []string{"org", "key-policy"} {
		for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
			t.Run(fmt.Sprintf("%s/%s", source, action), func(t *testing.T) {
				gcfg := &tenant.GuardrailConfig{}
				check := &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: 0.5}
				if source == "org" {
					gcfg.Checks = map[string]*tenant.GuardrailCheck{"synthetic-check": check}
				} else {
					gcfg.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key_a"},
						Checks: map[string]*tenant.GuardrailCheck{"synthetic-check": check}}}
				}
				store := tenant.NewStore()
				store.Set("org", &tenant.OrgConfig{Guardrails: gcfg})
				plugin := NewPlugin(NewEngine(config.GuardrailsConfig{MisconfiguredAction: action}, nil), nil, nil, nil, store)
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "org", "key_a"
				if _, err := plugin.BindRealtime(rc, RealtimeTextBoth); err == nil || err.Code != "realtime_guardrail_unsupported" {
					t.Fatalf("want the session refused, got %v", err)
				}
				if rc.Metadata[MisconfiguredMetadataKey] != "" {
					t.Fatalf("a refused session was flagged: %q", rc.Metadata[MisconfiguredMetadataKey])
				}
			})
		}
	}
}

// A key policy's check whose config did not decode can never run: on a
// speech session warn leaves it out and flags the session, block refuses it.
func TestRealtimeKeyPolicyCheckThatCannotRun(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		t.Run(action, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{
				ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key_a"},
				Checks: map[string]*tenant.GuardrailCheck{"synthetic-check": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5, ConfigurationError: "invalid_config"}},
			}}}})
			plugin := NewPlugin(NewEngine(config.GuardrailsConfig{MisconfiguredAction: action}, nil), map[string]Guardrail{}, nil, nil, store)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "org", "key_a"
			bound, err := plugin.BindRealtime(rc, RealtimeTextBoth)
			if action == MisconfiguredBlock {
				if err == nil || err.Code != "realtime_guardrail_unsupported" {
					t.Fatalf("block mode must refuse, got %v", err)
				}
				return
			}
			if err != nil || bound.Has(StagePre) || bound.Has(StagePost) || rc.Metadata[MisconfiguredMetadataKey] != "1" {
				t.Fatalf("err=%v flag=%q, want the check left out and flagged", err, rc.Metadata[MisconfiguredMetadataKey])
			}
		})
	}
}
