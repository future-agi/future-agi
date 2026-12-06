package guardrails_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const misconfiguredReason = "synthetic check: missing eval_id"

func misconfiguredResult() *g.CheckResult { return g.ConfigurationFailure(misconfiguredReason) }
func outageResult() *g.CheckResult {
	return g.ExecutionFailure("synthetic check: provider unavailable")
}

// failureCase is one row of the matrix {warn, block} x {misconfigured, outage}
// x {fail_open true, false}.
type failureCase struct {
	action        string
	misconfigured bool
	failOpen      bool
}

func (c failureCase) name() string {
	kind := "outage"
	if c.misconfigured {
		kind = "misconfigured"
	}
	return fmt.Sprintf("%s/%s/fail_open=%v", c.action, kind, c.failOpen)
}

func (c failureCase) result() *g.CheckResult {
	if c.misconfigured {
		return misconfiguredResult()
	}
	return outageResult()
}

// wantBlock: fail_open=false refuses every failed check; under fail_open an
// outage is admitted, and a misconfigured check is admitted in warn mode only.
func (c failureCase) wantBlock() bool {
	if !c.failOpen {
		return true
	}
	return c.misconfigured && c.action == g.MisconfiguredBlock
}

// wantReport: only a misconfigured check that warn mode admitted is reported.
func (c failureCase) wantReport() bool {
	return c.failOpen && c.misconfigured && c.action == g.MisconfiguredWarn
}

func failureMatrix() []failureCase {
	var cases []failureCase
	for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, misconfigured := range []bool{true, false} {
			for _, failOpen := range []bool{true, false} {
				cases = append(cases, failureCase{action, misconfigured, failOpen})
			}
		}
	}
	return cases
}

// fakeCounter records CounterInc calls: calls as name{label=value,...} with
// the labels sorted, and labels as given.
type fakeCounter struct {
	mu     sync.Mutex
	calls  []string
	labels []map[string]string
}

func (f *fakeCounter) CounterInc(name, _ string, labels map[string]string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, counterCall(name, labels))
	f.labels = append(f.labels, labels)
}

// counterCall formats a counter increment as name{label=value,...}, labels
// sorted.
func counterCall(name string, labels map[string]string) string {
	pairs := make([]string, 0, len(labels))
	for k, v := range labels {
		pairs = append(pairs, k+"="+v)
	}
	sort.Strings(pairs)
	return name + "{" + strings.Join(pairs, ",") + "}"
}

func (f *fakeCounter) count() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.calls)
}

// captureLogs sends slog's default output to a buffer for the test.
func captureLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return &buf
}

// misconfiguredLogs returns the guardrail_misconfigured records in buf.
func misconfiguredLogs(t *testing.T, buf *bytes.Buffer) []map[string]any {
	t.Helper()
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
		if line == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatalf("log line is not JSON: %q", line)
		}
		if record["msg"] == "guardrail_misconfigured" {
			records = append(records, record)
		}
	}
	return records
}

func assertReported(t *testing.T, c failureCase, buf *bytes.Buffer, counter *fakeCounter, requests int) {
	t.Helper()
	records := misconfiguredLogs(t, buf)
	if !c.wantReport() {
		if len(records) != 0 || counter.count() != 0 {
			t.Fatalf("reported %d logs, %d counts; want none", len(records), counter.count())
		}
		return
	}
	if len(records) != requests || counter.count() != requests {
		t.Fatalf("reported %d logs, %d counts; want %d of each", len(records), counter.count(), requests)
	}
	for _, record := range records {
		if record["level"] != "ERROR" || record["guardrail"] != "check" ||
			record["reason"] != g.ErrGuardrailMisconfigured.Error() {
			t.Fatalf("unexpected record: %v", record)
		}
		// The check's own message is never logged, only the sentinel reason.
		if strings.Contains(fmt.Sprint(record), misconfiguredReason) {
			t.Fatalf("record carries the check's message: %v", record)
		}
	}
	// The counter carries a reason only, never the name the org chose.
	for _, call := range counter.calls {
		if call != "agentcc_guardrail_misconfigured_total{reason=admitted}" {
			t.Fatalf("unexpected counter call %q", call)
		}
	}
}

func TestConfigurationFailureWrapsTheSentinel(t *testing.T) {
	cr := g.ConfigurationFailure("synthetic check: missing api_key or secret_key")
	if cr.Pass || cr.Score != 1 || cr.Message != "synthetic check: missing api_key or secret_key" {
		t.Fatalf("unexpected result shape: %+v", cr)
	}
	if !errors.Is(cr.Err, g.ErrGuardrailMisconfigured) {
		t.Fatalf("Err = %v, want it to wrap ErrGuardrailMisconfigured", cr.Err)
	}
	if errors.Is(outageResult().Err, g.ErrGuardrailMisconfigured) {
		t.Fatal("an execution failure must not read as a configuration failure")
	}
}

// orgPlugin is the plugin over an organization config with a failing "check"
// and a passing "other" check, so the parallel mode runs the failing check on
// its own goroutine. The engine's fail_open is the opposite of the org's: only
// the org's own decides, while misconfigured_action comes from the gateway.
func orgPlugin(t *testing.T, c failureCase, mode string, counter *fakeCounter) *g.GuardrailPlugin {
	t.Helper()
	raw := fmt.Sprintf(`{"fail_open":%v,"pipeline_mode":%q,"checks":{`+
		`"check":{"enabled":true,"action":"block","confidence_threshold":0.5},`+
		`"other":{"enabled":true,"action":"block","confidence_threshold":0.5}}}`, c.failOpen, mode)
	var gc tenant.GuardrailConfig
	if err := json.Unmarshal([]byte(raw), &gc); err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
	engine := g.NewEngine(config.GuardrailsConfig{
		FailOpen:            !c.failOpen,
		MisconfiguredAction: c.action,
		DefaultTimeout:      time.Second,
	}, nil)
	engine.SetMetrics(counter)
	registry := map[string]g.Guardrail{
		"check": acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
			return c.result()
		}},
		"other": acceptanceCheck{name: "other", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
			return &g.CheckResult{Pass: true}
		}},
	}
	return g.NewPlugin(engine, registry, nil, nil, store)
}

// Dynamic org checks, in both pipeline modes. Two requests each: warn mode
// reports every admitted request.
func TestOrgMisconfiguredActionMatrix(t *testing.T) {
	for _, c := range failureMatrix() {
		for _, mode := range []string{"sequential", "parallel"} {
			t.Run(fmt.Sprintf("%s/%s", c.name(), mode), func(t *testing.T) {
				logs := captureLogs(t)
				counter := &fakeCounter{}
				p := orgPlugin(t, c, mode, counter)
				for range 2 {
					assertDecision(t, p, c.wantBlock(), http.StatusServiceUnavailable)
				}
				assertReported(t, c, logs, counter, 2)
				for _, record := range misconfiguredLogs(t, logs) {
					if record["org_id"] != "synthetic-org" {
						t.Fatalf("org_id = %v, want synthetic-org", record["org_id"])
					}
				}
			})
		}
	}
}

// Static engine rules: handleError applies the same matrix through the
// engine's own fail_open.
func TestEngineMisconfiguredActionMatrix(t *testing.T) {
	for _, c := range failureMatrix() {
		t.Run(c.name(), func(t *testing.T) {
			logs := captureLogs(t)
			counter := &fakeCounter{}
			check := acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
				return c.result()
			}}
			engine := g.NewEngine(config.GuardrailsConfig{
				Enabled:             true,
				FailOpen:            c.failOpen,
				MisconfiguredAction: c.action,
				DefaultTimeout:      time.Second,
				Rules: []config.GuardrailRuleConfig{
					{Name: "check", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
				},
			}, map[string]g.Guardrail{"check": check})
			engine.SetMetrics(counter)

			for range 2 {
				result := engine.RunPre(context.Background(), &g.CheckInput{
					Request:  &models.ChatCompletionRequest{Model: "gpt-4o"},
					Metadata: map[string]string{"org_id": "synthetic-org"},
				}, nil, policy.RequestPolicyNone)
				if result.Blocked != c.wantBlock() {
					t.Fatalf("blocked=%v want=%v", result.Blocked, c.wantBlock())
				}
				if c.wantBlock() && !result.Unavailable {
					t.Fatal("a failed check must block as unavailable, not as a content decision")
				}
			}
			assertReported(t, c, logs, counter, 2)
		})
	}
}

// The default is warn: a config that leaves misconfigured_action out (or a
// zero-value config) admits a misconfigured check under fail_open.
func TestMisconfiguredActionDefaultsToWarn(t *testing.T) {
	if got := config.DefaultConfig().Guardrails.MisconfiguredAction; got != g.MisconfiguredWarn {
		t.Fatalf("default misconfigured_action = %q, want warn", got)
	}
	if got := g.NewEngine(config.GuardrailsConfig{}, nil).MisconfiguredAction(); got != g.MisconfiguredWarn {
		t.Fatalf("zero-value misconfigured_action = %q, want warn", got)
	}
}
