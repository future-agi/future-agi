package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An organization's own alert channels receive its managed spend anomaly
// alerts through the same guarded egress dialer as its other alerts:
// a loopback, private or metadata
// URL is refused unless the operator listed it in mcp.egress.private_allow.
// The operator's own config.yaml channels are trusted and keep a plain
// client.

// anomalyRecorder is an HTTP listener on loopback that counts the alerts it
// receives and keeps the last one's org header and alert name.
type anomalyRecorder struct {
	srv       *httptest.Server
	mu        sync.Mutex
	hits      int
	orgHeader string
	alertName string
}

func newAnomalyRecorder(t *testing.T) *anomalyRecorder {
	t.Helper()
	r := &anomalyRecorder{}
	r.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		var body struct {
			Alert string `json:"alert"`
		}
		_ = json.NewDecoder(req.Body).Decode(&body)
		r.mu.Lock()
		r.hits++
		r.orgHeader = req.Header.Get("X-Org-Chosen")
		r.alertName = body.Alert
		r.mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(r.srv.Close)
	return r
}

func (r *anomalyRecorder) seen() (hits int, orgHeader, alertName string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.hits, r.orgHeader, r.alertName
}

func anomalyEgress(t *testing.T, allow ...string) *egress.Dialer {
	t.Helper()
	d, err := egress.New(egress.Options{PrivateAllow: allow})
	if err != nil {
		t.Fatalf("egress.New(%v): %v", allow, err)
	}
	return d
}

// anomalyTenants is a tenant store holding org-a with alerting on and the
// given channels, each carrying a header the org chose.
func anomalyTenants(channels ...*tenant.AlertChannelConfig) *tenant.Store {
	for _, ch := range channels {
		ch.Headers = map[string]string{"X-Org-Chosen": "org-a"}
	}
	store := tenant.NewStore()
	store.Set("org-a", &tenant.OrgConfig{Alerting: &tenant.AlertingConfig{Enabled: true, Channels: channels}})
	return store
}

// operatorAlerting is the operator's config.yaml alerting with one webhook
// channel, "ops", at url.
func operatorAlerting(url string) config.AlertingConfig {
	return config.AlertingConfig{Enabled: true, Channels: []config.AlertChannelConfig{{Name: "ops", Type: "webhook", URL: url}}}
}

func TestSpendAnomalyChannelsIncludeTeams(t *testing.T) {
	operator := config.AlertingConfig{
		Enabled:  true,
		Channels: []config.AlertChannelConfig{{Name: "ops-teams", Type: "teams", URL: "https://teams.example/ops"}},
	}
	store := anomalyTenants(&tenant.AlertChannelConfig{
		Name: "org-teams", Type: "teams", URL: "https://teams.example/org",
	})

	channels, names := anomalyChannels(operator, store, anomalyEgress(t), "org-a")
	if !slices.Contains(names, "ops-teams") || !slices.Contains(names, "org:org-teams") {
		t.Fatalf("Teams channels %v missing operator or org target", names)
	}
	if _, ok := channels["ops-teams"].(*alertpkg.TeamsChannel); !ok {
		t.Fatalf("operator Teams channel has type %T", channels["ops-teams"])
	}
	if _, ok := channels["org:org-teams"].(*alertpkg.TeamsChannel); !ok {
		t.Fatalf("org Teams channel has type %T", channels["org:org-teams"])
	}
}

func testAnomalyAlert() alertpkg.Alert {
	return alertpkg.Alert{Name: spendguard.EventKindAnomaly, Metric: "managed_spend_usd_1h", Value: 2, Threshold: 1,
		Condition: ">", Window: "5m0s", FiredAt: time.Now(), Service: "agentcc-gateway"}
}

func hourlyAnomaly() spendguard.AnomalyEvent {
	return spendguard.AnomalyEvent{OrgID: "org-a", Reason: spendguard.AnomalyHourlyThreshold, Spend1hUSD: 2, AlertUSDPerHour: 0.01}
}

// TestSpendAnomalyOrgChannelsRefuseInternalAddresses: with no operator
// exception, the org's webhook and slack channels on loopback and its webhook
// on the cloud metadata address are refused by the egress dialer before any
// connection, while the operator's channel on loopback still receives the
// alert.
func TestSpendAnomalyOrgChannelsRefuseInternalAddresses(t *testing.T) {
	ops := newAnomalyRecorder(t)
	internal := newAnomalyRecorder(t)
	store := anomalyTenants(
		&tenant.AlertChannelConfig{Name: "internal", Type: "webhook", URL: internal.srv.URL + "/internal-only"},
		&tenant.AlertChannelConfig{Name: "internal-slack", Type: "slack", URL: internal.srv.URL + "/internal-slack"},
		&tenant.AlertChannelConfig{Name: "metadata", Type: "webhook", URL: "http://169.254.169.254/hook"},
	)

	channels, names := anomalyChannels(operatorAlerting(ops.srv.URL+"/ops"), store, anomalyEgress(t), "org-a")
	for _, want := range []string{"ops", "org:internal", "org:internal-slack", "org:metadata"} {
		if !slices.Contains(names, want) || channels[want] == nil {
			t.Fatalf("anomaly channels %v have no %q", names, want)
		}
	}

	for _, c := range []struct {
		name   string
		reason egress.Reason
	}{
		{"org:internal", egress.ReasonNotAllowed},
		{"org:internal-slack", egress.ReasonNotAllowed},
		{"org:metadata", egress.ReasonForbidden},
	} {
		err := channels[c.name].Send(testAnomalyAlert())
		var refused *egress.RefusedError
		if !errors.As(err, &refused) || refused.Reason != c.reason {
			t.Errorf("%s: Send error %v, want the egress dialer's refusal (%s)", c.name, err, c.reason)
		}
	}
	if hits, _, _ := internal.seen(); hits != 0 {
		t.Fatalf("the org's loopback channels were reached %d times; the egress dialer did not refuse them", hits)
	}

	if err := channels["ops"].Send(testAnomalyAlert()); err != nil {
		t.Fatalf("the operator's channel: %v", err)
	}
	if hits, _, _ := ops.seen(); hits != 1 {
		t.Fatalf("the operator's channel was reached %d times, want 1", hits)
	}
}

// TestSpendAnomalyAlertReachesOperatorNotOrgLoopback: a whole hourly
// anomaly alert goes to the operator's channel and never to the org's
// loopback one.
func TestSpendAnomalyAlertReachesOperatorNotOrgLoopback(t *testing.T) {
	ops := newAnomalyRecorder(t)
	internal := newAnomalyRecorder(t)
	store := anomalyTenants(&tenant.AlertChannelConfig{Name: "internal", Type: "webhook", URL: internal.srv.URL + "/internal-only"})

	channels, names := anomalyChannels(operatorAlerting(ops.srv.URL+"/ops"), store, anomalyEgress(t), "org-a")
	sender := alertpkg.NewSender()
	sendAnomalyAlert(sender, channels, names, hourlyAnomaly())
	drainCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if unsent := sender.Close(drainCtx); unsent != 0 {
		t.Fatalf("sender.Close left %d unsent alerts", unsent)
	}

	if hits, _, name := ops.seen(); hits != 1 || name != spendguard.EventKindAnomaly {
		t.Fatalf("the operator's channel got %d alerts (last %q), want 1 %s", hits, name, spendguard.EventKindAnomaly)
	}
	if hits, _, _ := internal.seen(); hits != 0 {
		t.Fatalf("the org's loopback channel was reached %d times", hits)
	}
}

// TestSpendAnomalyOrgChannelListedTargetDelivers: once the operator lists the
// address in mcp.egress.private_allow, the org's channel there receives the
// anomaly alert with the org's own header.
func TestSpendAnomalyOrgChannelListedTargetDelivers(t *testing.T) {
	listed := newAnomalyRecorder(t)
	store := anomalyTenants(&tenant.AlertChannelConfig{Name: "hook", Type: "webhook", URL: listed.srv.URL + "/hook"})
	dialer := anomalyEgress(t, strings.TrimPrefix(listed.srv.URL, "http://"))

	channels, names := anomalyChannels(config.AlertingConfig{}, store, dialer, "org-a")
	sender := alertpkg.NewSender()
	sendAnomalyAlert(sender, channels, names, hourlyAnomaly())
	drainCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if unsent := sender.Close(drainCtx); unsent != 0 {
		t.Fatalf("sender.Close left %d unsent alerts", unsent)
	}

	hits, header, name := listed.seen()
	if hits != 1 || header != "org-a" || name != spendguard.EventKindAnomaly {
		t.Fatalf("the listed org channel got %d alerts (header %q, alert %q), want 1 with the org's header", hits, header, name)
	}
}

// TestSpendAnomalyNilEgressRefusesLoopback: without a dialer the org's
// channels still get the guard with no exceptions.
func TestSpendAnomalyNilEgressRefusesLoopback(t *testing.T) {
	internal := newAnomalyRecorder(t)
	store := anomalyTenants(&tenant.AlertChannelConfig{Name: "internal", Type: "webhook", URL: internal.srv.URL + "/internal-only"})

	channels, _ := anomalyChannels(config.AlertingConfig{}, store, nil, "org-a")
	err := channels["org:internal"].Send(testAnomalyAlert())
	var refused *egress.RefusedError
	if !errors.As(err, &refused) {
		t.Fatalf("Send error %v, want the egress dialer's refusal", err)
	}
	if hits, _, _ := internal.seen(); hits != 0 {
		t.Fatalf("the org's loopback channel was reached %d times without a dialer", hits)
	}
}

// TestSpendAnomalyOrgAlertingOffSendsNothingToOrg: an org whose alerting is
// off gets no anomaly channel of its own.
func TestSpendAnomalyOrgAlertingOffSendsNothingToOrg(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-a", &tenant.OrgConfig{Alerting: &tenant.AlertingConfig{Enabled: false, Channels: []*tenant.AlertChannelConfig{
		{Name: "hook", Type: "webhook", URL: "https://hooks.example.com/a"},
	}}})
	channels, names := anomalyChannels(config.AlertingConfig{}, store, anomalyEgress(t), "org-a")
	if len(channels) != 0 || len(names) != 0 {
		t.Fatalf("an org with alerting off has anomaly channels %v", names)
	}
}

type panicAnomalyChannel struct{}

func (panicAnomalyChannel) Send(alertpkg.Alert) error { panic("anomaly webhook boom") }

// TestSpendAnomalyAlertDrainsOnGracefulShutdown verifies that an in-flight
// spend anomaly alert sent to a slow channel still arrives inside the
// graceful shutdown drain window.
func TestSpendAnomalyAlertDrainsOnGracefulShutdown(t *testing.T) {
	started := make(chan struct{}, 1)
	var mu sync.Mutex
	var hits int
	var alertName string
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		select {
		case started <- struct{}{}:
		default:
		}
		time.Sleep(100 * time.Millisecond)
		var body struct {
			Alert string `json:"alert"`
		}
		_ = json.NewDecoder(req.Body).Decode(&body)
		mu.Lock()
		hits++
		alertName = body.Alert
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(slow.Close)

	channels, names := anomalyChannels(operatorAlerting(slow.URL+"/ops"), nil, anomalyEgress(t), "org-a")
	sender := alertpkg.NewSender()
	sendAnomalyAlert(sender, channels, names, hourlyAnomaly())

	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("slow anomaly channel did not receive request in time")
	}

	summary := executeGracefulShutdown(context.Background(), 2*time.Second, shutdownDrainTargets{
		closeAlerts: sender.Close,
	})
	if summary.AlertsUnsent != 0 {
		t.Fatalf("shutdown left %d unsent anomaly alerts, want 0", summary.AlertsUnsent)
	}

	mu.Lock()
	gotHits, gotName := hits, alertName
	mu.Unlock()
	if gotHits != 1 || gotName != spendguard.EventKindAnomaly {
		t.Fatalf("slow channel got %d alerts (last %q), want 1 %s", gotHits, gotName, spendguard.EventKindAnomaly)
	}
}

// TestSpendAnomalyAlertRecoversChannelPanic verifies that a panicking anomaly
// alert channel is recovered by the background sender and releases its slot.
func TestSpendAnomalyAlertRecoversChannelPanic(t *testing.T) {
	sender := alertpkg.NewSender()
	sendAnomalyAlert(sender, map[string]alertpkg.Channel{"bad": panicAnomalyChannel{}}, []string{"bad"}, hourlyAnomaly())
	drainCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if unsent := sender.Close(drainCtx); unsent != 0 {
		t.Fatalf("sender.Close left %d unsent alerts after panic", unsent)
	}
}

// The spend guard finds a reached credit budget or spend limit where the
// platform writes it: in database 0, while the gateway keeps its own state in 4.
func TestSpendGuardSeesAPauseInThePlatformsDatabase(t *testing.T) {
	for _, scope := range []string{"managed_spend", "total_spend"} {
		t.Run(scope, func(t *testing.T) {
			address := startTestRedis(t, map[int]map[string]string{0: {"pause:org-1:" + scope: time.Now().UTC().Format("2006-01")}})
			shared, err := redisstate.NewClient(redisstate.Config{Address: address, Password: quotaTestPassword, DB: 4})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = shared.Close() })
			admit := func(quotaURL, org string) *models.APIError {
				cfg := config.DefaultConfig()
				cfg.Redis.QuotaURL = quotaURL
				quota, err := newQuotaPlugin(cfg, shared)
				if err != nil {
					t.Fatal(err)
				}
				d := &wiringDeps{cfg: cfg, redis: shared, quota: quota}
				if err := initSpendGuard(d); err != nil {
					t.Fatal(err)
				}
				return d.spendGuard.Admit(context.Background(), org, "key-1", 100, "hold-1")
			}

			if refusal := admit("", "org-1"); refusal != nil {
				t.Fatalf("without a quota URL the guard reads its own database, got %+v", refusal)
			}
			if refusal := admit(quotaURL(address, 0), "org-1"); refusal == nil || refusal.Code != "managed_spend_paused" {
				t.Fatalf("refusal = %+v, want managed_spend_paused", refusal)
			}
			if refusal := admit(quotaURL(address, 0), "org-2"); refusal != nil {
				t.Fatalf("an organization without a pause is refused: %+v", refusal)
			}
			if refusal := admit("redis://:other@"+address+"/0", "org-1"); refusal == nil || refusal.Status != http.StatusServiceUnavailable {
				t.Fatalf("refusal = %+v, want 503 while the pause cannot be read", refusal)
			}
		})
	}
}
