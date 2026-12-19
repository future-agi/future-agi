package alerting

import (
	"strings"
	"testing"
	"time"
)

func TestFilterMatches(t *testing.T) {
	checkout := Request{
		KeyID:       "key_abc",
		KeyName:     "checkout-prod",
		Metadata:    map[string]string{"application": "checkout", "service": "cart", "featureId": "f-1"},
		StatusClass: StatusClassServer,
	}
	cases := []struct {
		name   string
		filter *Filter
		want   bool
	}{
		{"nil filter matches", nil, true},
		{"empty filter matches", &Filter{}, true},
		{"key by gateway key id", &Filter{APIKeys: []string{"key_abc"}}, true},
		{"key by name (saved before ids)", &Filter{APIKeys: []string{"checkout-prod"}}, true},
		// The platform's own row id never reaches the gateway, so it never
		// matches; the console stores gateway key ids instead.
		{"platform row id", &Filter{APIKeys: []string{"6f0c0e4e-0000-4000-8000-000000000001"}}, false},
		{"key is case-sensitive", &Filter{APIKeys: []string{"Checkout-Prod"}}, false},
		{"metadata is case-sensitive", &Filter{Metadata: map[string][]string{"application": {"Checkout"}}}, false},
		{"other key", &Filter{APIKeys: []string{"billing-prod"}}, false},
		{"application matches", &Filter{Metadata: map[string][]string{"application": {"search", "checkout"}}}, true},
		{"application differs", &Filter{Metadata: map[string][]string{"application": {"search"}}}, false},
		{"metadata key missing on request", &Filter{Metadata: map[string][]string{"team": {"payments"}}}, false},
		{"every part must match", &Filter{
			APIKeys:  []string{"checkout-prod"},
			Metadata: map[string][]string{"service": {"cart"}, "featureId": {"f-2"}},
		}, false},
		{"status class matches", &Filter{StatusClasses: []string{StatusClassServer, StatusClassProvider}}, true},
		{"status class differs", &Filter{StatusClasses: []string{StatusClassClient}}, false},
	}
	for _, tc := range cases {
		if got := tc.filter.Matches(checkout); got != tc.want {
			t.Errorf("%s: Matches = %v, want %v", tc.name, got, tc.want)
		}
	}
	if (&Filter{StatusClasses: []string{StatusClassClient}}).Matches(Request{}) {
		t.Error("a request that did not fail has no status class, so it must not match a status filter")
	}
}

func TestRecordRequestRoutesByFilter(t *testing.T) {
	teamA, teamB := &captureChannel{}, &captureChannel{}
	ruleA := NewRule("checkout-errors", "error_count", ">=", 1, time.Minute, 0, []string{"a"}).
		WithFilter(&Filter{Metadata: map[string][]string{"application": {"checkout"}}})
	ruleB := NewRule("billing-errors", "error_count", ">=", 1, time.Minute, 0, []string{"b"}).
		WithFilter(&Filter{APIKeys: []string{"billing-prod"}, StatusClasses: []string{StatusClassClient}})
	mgr := NewManagerWithChannels([]*Rule{ruleA, ruleB}, map[string]Channel{"a": teamA, "b": teamB})

	mgr.RecordRequest(Request{
		KeyName:     "checkout-prod",
		Metadata:    map[string]string{"application": "checkout"},
		StatusClass: StatusClassServer,
	}, map[string]float64{"error_count": 1})
	mgr.Evaluate()

	if len(teamA.alerts) != 1 {
		t.Fatalf("checkout channel got %d alerts, want 1", len(teamA.alerts))
	}
	if len(teamB.alerts) != 0 {
		t.Fatalf("billing channel got %d alerts for a checkout error, want 0", len(teamB.alerts))
	}
	got := teamA.alerts[0].Filters
	if got == nil || got.Metadata["application"][0] != "checkout" {
		t.Fatalf("alert payload filters = %+v, want the rule's application filter", got)
	}

	// A billing 5xx is not the 4xx class the billing rule counts.
	mgr.RecordRequest(Request{KeyName: "billing-prod", StatusClass: StatusClassServer}, map[string]float64{"error_count": 1})
	mgr.Evaluate()
	if len(teamB.alerts) != 0 {
		t.Fatalf("billing channel got %d alerts for a 5xx, want 0", len(teamB.alerts))
	}
	mgr.RecordRequest(Request{KeyName: "billing-prod", StatusClass: StatusClassClient}, map[string]float64{"error_count": 1})
	mgr.Evaluate()
	if len(teamB.alerts) != 1 {
		t.Fatalf("billing channel got %d alerts for a billing 4xx, want 1", len(teamB.alerts))
	}
}

func TestEmptyFilterCountsEveryRequest(t *testing.T) {
	ch := &captureChannel{}
	rule := NewRule("all", "request_count", ">=", 2, time.Minute, 0, []string{"c"}).WithFilter(&Filter{})
	if rule.Filter != nil {
		t.Fatal("an empty filter must be stored as no filter")
	}
	mgr := NewManagerWithChannels([]*Rule{rule}, map[string]Channel{"c": ch})
	mgr.RecordRequest(Request{}, map[string]float64{"request_count": 1})
	mgr.RecordRequest(Request{KeyName: "any"}, map[string]float64{"request_count": 1})
	mgr.Evaluate()
	if len(ch.alerts) != 1 || ch.alerts[0].Filters != nil {
		t.Fatalf("alerts = %+v, want one alert with no filters", ch.alerts)
	}
}

func TestSlackTextNamesTheFilter(t *testing.T) {
	text := slackText(Alert{Name: "r", Metric: "error_count", Filters: &Filter{
		APIKeys:       []string{"checkout-prod"},
		Metadata:      map[string][]string{"service": {"cart"}, "application": {"checkout"}},
		StatusClasses: []string{"5xx"},
	}})
	want := "Filter: keys checkout-prod | application checkout | service cart | status 5xx"
	if !strings.Contains(text, want) {
		t.Fatalf("slack text %q does not contain %q", text, want)
	}
	if strings.Contains(slackText(Alert{Name: "r"}), "Filter:") {
		t.Fatal("an unfiltered rule's Slack text must not name a filter")
	}
}
