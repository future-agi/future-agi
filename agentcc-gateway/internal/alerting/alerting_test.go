package alerting

import (
	"maps"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// captureChannel records alerts for test assertions.
type captureChannel struct {
	mu     sync.Mutex
	alerts []Alert
}

func (c *captureChannel) Send(alert Alert) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.alerts = append(c.alerts, alert)
	return nil
}

func (c *captureChannel) Alerts() []Alert {
	c.mu.Lock()
	defer c.mu.Unlock()
	cp := make([]Alert, len(c.alerts))
	copy(cp, c.alerts)
	return cp
}

func TestWindowCounter_RecordAndSum(t *testing.T) {
	wc := NewWindowCounter(time.Minute, 60)
	wc.Record(5)
	wc.Record(3)
	wc.Record(2)

	sum := wc.Sum()
	if sum != 10 {
		t.Fatalf("Sum() = %f, want 10", sum)
	}
}

func TestWindowCounter_ZeroBuckets(t *testing.T) {
	wc := NewWindowCounter(time.Minute, 60)
	if wc.Sum() != 0 {
		t.Fatalf("empty counter Sum() = %f, want 0", wc.Sum())
	}
}

func TestWindowCounter_DefaultBuckets(t *testing.T) {
	wc := NewWindowCounter(time.Minute, 0)
	if wc.nBuckets != 60 {
		t.Fatalf("nBuckets = %d, want 60", wc.nBuckets)
	}
}

func TestConditionMet(t *testing.T) {
	tests := []struct {
		value     float64
		condition string
		threshold float64
		want      bool
	}{
		{10, ">=", 10, true},
		{11, ">=", 10, true},
		{9, ">=", 10, false},
		{11, ">", 10, true},
		{10, ">", 10, false},
		{10, "<=", 10, true},
		{9, "<=", 10, true},
		{11, "<=", 10, false},
		{9, "<", 10, true},
		{10, "<", 10, false},
		{10, "==", 10, true},
		{11, "==", 10, false},
		{10, "??", 10, false},
	}

	for _, tc := range tests {
		got := conditionMet(tc.value, tc.condition, tc.threshold)
		if got != tc.want {
			t.Errorf("conditionMet(%f, %q, %f) = %v, want %v", tc.value, tc.condition, tc.threshold, got, tc.want)
		}
	}
}

func TestManager_RecordAndEvaluate_Fires(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("high-errors", "error_count", ">=", 5, time.Minute, 0, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	// Record enough to trigger.
	for i := 0; i < 5; i++ {
		mgr.Record("error_count", 1)
	}
	mgr.Evaluate()

	alerts := ch.Alerts()
	if len(alerts) != 1 {
		t.Fatalf("expected 1 alert, got %d", len(alerts))
	}
	if alerts[0].Name != "high-errors" {
		t.Fatalf("alert name = %q, want high-errors", alerts[0].Name)
	}
	if alerts[0].Value != 5 {
		t.Fatalf("alert value = %f, want 5", alerts[0].Value)
	}
	if alerts[0].Service != "agentcc-gateway" {
		t.Fatalf("service = %q, want agentcc-gateway", alerts[0].Service)
	}
}

func TestOrganizationAlertPayloadIncludesScopeAndDashboard(t *testing.T) {
	t.Setenv("AGENTCC_CONSOLE_URL", "https://console.example.test")
	ch := &captureChannel{}
	rule := NewRule("org-errors", "error_count", ">=", 1, time.Minute, 0, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch}, "org-a")
	mgr.Record("error_count", 1)
	mgr.Evaluate()
	alerts := ch.Alerts()
	if len(alerts) != 1 {
		t.Fatalf("alerts = %d, want 1", len(alerts))
	}
	if alerts[0].Org != "org-a" || alerts[0].Scope != "organization" {
		t.Fatalf("org/scope = %q/%q, want org-a/organization", alerts[0].Org, alerts[0].Scope)
	}
	if alerts[0].Dashboard != "https://console.example.test/dashboard/gateway/monitoring" {
		t.Fatalf("dashboard_url = %q", alerts[0].Dashboard)
	}
}

func TestManager_RecordAndEvaluate_NoFire(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("high-errors", "error_count", ">=", 10, time.Minute, 0, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	mgr.Record("error_count", 5)
	mgr.Evaluate()

	if len(ch.Alerts()) != 0 {
		t.Fatal("should not fire when below threshold")
	}
}

func TestWindowCounter_Mean(t *testing.T) {
	wc := NewWindowCounter(time.Minute, 60)
	if _, ok := wc.Mean(); ok {
		t.Fatal("an empty counter has no mean")
	}

	wc.Record(100)
	wc.Record(300)

	mean, ok := wc.Mean()
	if !ok || mean != 200 {
		t.Fatalf("Mean() = (%f, %v), want (200, true)", mean, ok)
	}
}

// A latency rule must look at how slow requests were, not at how many there were.
func TestManager_LatencyAvgComparesTheMeanNotTheSum(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("slow", "latency_avg", ">", 2000, time.Minute, 0, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	// Ten fast requests: 5000 ms in total, 500 ms on average.
	for i := 0; i < 10; i++ {
		mgr.Record("latency_avg", 500)
	}
	mgr.Evaluate()
	if n := len(ch.Alerts()); n != 0 {
		t.Fatalf("fired %d alerts on ten 500 ms requests; the mean is under the 2000 ms threshold", n)
	}

	// Ten slow ones pull the mean to 2750 ms.
	for i := 0; i < 10; i++ {
		mgr.Record("latency_avg", 5000)
	}
	mgr.Evaluate()
	alerts := ch.Alerts()
	if len(alerts) != 1 {
		t.Fatalf("expected 1 alert once the mean passed the threshold, got %d", len(alerts))
	}
	if alerts[0].Value != 2750 {
		t.Fatalf("alert value = %f, want the mean 2750", alerts[0].Value)
	}
}

func TestManager_LatencyAvgWithNoRequestsDoesNotFire(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("fast", "latency_avg", "<", 100, time.Minute, 0, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	mgr.Evaluate()

	if n := len(ch.Alerts()); n != 0 {
		t.Fatalf("fired %d alerts with no request in the window", n)
	}
}

func TestManager_Cooldown(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("test", "error_count", ">=", 1, time.Minute, 10*time.Second, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	mgr.Record("error_count", 5)

	// First evaluation fires.
	mgr.Evaluate()
	if len(ch.Alerts()) != 1 {
		t.Fatalf("expected 1 alert, got %d", len(ch.Alerts()))
	}

	// Second evaluation within cooldown — should NOT fire again.
	mgr.Evaluate()
	if len(ch.Alerts()) != 1 {
		t.Fatalf("expected still 1 alert (cooldown), got %d", len(ch.Alerts()))
	}
}

func TestManager_CooldownExpires(t *testing.T) {
	ch := &captureChannel{}
	// Use tiny cooldown for test.
	rule := NewRule("test", "error_count", ">=", 1, time.Minute, 10*time.Millisecond, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	mgr.Record("error_count", 5)

	mgr.Evaluate()
	if len(ch.Alerts()) != 1 {
		t.Fatalf("expected 1 alert, got %d", len(ch.Alerts()))
	}

	// Wait for cooldown to expire.
	time.Sleep(20 * time.Millisecond)
	mgr.Evaluate()
	if len(ch.Alerts()) != 2 {
		t.Fatalf("expected 2 alerts after cooldown, got %d", len(ch.Alerts()))
	}
}

func TestManager_MultipleRules(t *testing.T) {
	ch := &captureChannel{}
	rules := []*Rule{
		NewRule("errors", "error_count", ">=", 5, time.Minute, 0, []string{"test"}),
		NewRule("cost", "cost_total", ">=", 100, time.Minute, 0, []string{"test"}),
	}
	mgr := NewManagerWithChannels(rules, map[string]Channel{"test": ch})

	mgr.Record("error_count", 10)
	mgr.Record("cost_total", 50) // Below threshold.
	mgr.Evaluate()

	alerts := ch.Alerts()
	if len(alerts) != 1 {
		t.Fatalf("expected 1 alert (errors only), got %d", len(alerts))
	}
	if alerts[0].Name != "errors" {
		t.Fatalf("wrong alert fired: %q", alerts[0].Name)
	}
}

func TestManager_MultipleChannels(t *testing.T) {
	ch1 := &captureChannel{}
	ch2 := &captureChannel{}
	rule := NewRule("test", "error_count", ">=", 1, time.Minute, 0, []string{"ch1", "ch2"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"ch1": ch1, "ch2": ch2})

	mgr.Record("error_count", 5)
	mgr.Evaluate()

	if len(ch1.Alerts()) != 1 {
		t.Fatalf("ch1: expected 1 alert, got %d", len(ch1.Alerts()))
	}
	if len(ch2.Alerts()) != 1 {
		t.Fatalf("ch2: expected 1 alert, got %d", len(ch2.Alerts()))
	}
}

func TestManager_UnknownChannel(t *testing.T) {
	rule := NewRule("test", "error_count", ">=", 1, time.Minute, 0, []string{"nonexistent"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{})

	mgr.Record("error_count", 5)
	// Should not panic — just logs warning.
	mgr.Evaluate()
}

func TestManager_MetricMismatch(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("test", "error_count", ">=", 1, time.Minute, 0, []string{"test"})
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"test": ch})

	// Record a different metric.
	mgr.Record("cost_total", 100)
	mgr.Evaluate()

	if len(ch.Alerts()) != 0 {
		t.Fatal("should not fire for mismatched metric")
	}
}

func TestManager_RuleCount(t *testing.T) {
	rules := []*Rule{
		NewRule("a", "m", ">=", 1, time.Minute, 0, nil),
		NewRule("b", "m", ">=", 1, time.Minute, 0, nil),
	}
	mgr := NewManagerWithChannels(rules, nil)
	if mgr.RuleCount() != 2 {
		t.Fatalf("RuleCount() = %d, want 2", mgr.RuleCount())
	}
}

func TestLogChannel_Send(t *testing.T) {
	ch := &LogChannel{}
	alert := Alert{Name: "test", Metric: "error_count", Value: 10}
	if err := ch.Send(alert); err != nil {
		t.Fatalf("LogChannel.Send error: %v", err)
	}
}

func TestWindowCounter_Concurrent(t *testing.T) {
	wc := NewWindowCounter(time.Minute, 60)
	var wg sync.WaitGroup
	for i := 0; i < 100; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			wc.Record(1)
		}()
	}
	wg.Wait()

	sum := wc.Sum()
	if sum != 100 {
		t.Fatalf("Sum() = %f, want 100 after concurrent writes", sum)
	}
}

// A rule whose window the gateway cannot count over does not run, and does not
// stop the rules beside it.
func TestNewManager_SkipsRulesWithAnUnusableWindow(t *testing.T) {
	rule := func(name string, window time.Duration) config.AlertRuleConfig {
		return config.AlertRuleConfig{Name: name, Metric: "request_count", Condition: ">=", Threshold: 1, Window: window}
	}
	m := NewManager(config.AlertingConfig{Rules: []config.AlertRuleConfig{
		rule("1ns", time.Nanosecond),
		rule("59ns", 59*time.Nanosecond),
		rule("999ms", 999*time.Millisecond),
		rule("negative", -5*time.Minute),
		rule("unset", 0),
		rule("1s", time.Second),
	}})
	m.Record("request_count", 1)
	m.Evaluate()

	got := map[string]time.Duration{}
	for _, r := range m.rules {
		got[r.Name] = r.Window
	}
	want := map[string]time.Duration{"unset": time.Minute, "1s": time.Second}
	if !maps.Equal(got, want) {
		t.Fatalf("rules that run = %v, want %v", got, want)
	}
}

func TestWindowCounter_WindowShorterThanItsBuckets(t *testing.T) {
	for _, window := range []time.Duration{1, 59, 60} {
		w := NewWindowCounter(window, 60)
		w.Record(1)
		w.Sum()
		w.Mean()
	}
}
