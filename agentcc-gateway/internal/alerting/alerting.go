package alerting

import (
	"bytes"
	"crypto/hmac"
	cryptoRand "crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// MinWindow is the shortest window a rule can count over. A rule configured
// with a shorter one does not run.
const MinWindow = time.Second

// Manager holds alert rules and channels.
type Manager struct {
	rules        []*Rule
	channels     map[string]Channel
	orgID        string
	dashboardURL string
}

// Rule is a single alerting rule with a sliding window counter.
type Rule struct {
	Name      string
	Metric    string
	Condition string
	Threshold float64
	Window    time.Duration
	Cooldown  time.Duration
	Channels  []string
	// Severity is sent with every alert the rule fires (info, warning or
	// critical). An operator rule from config.yaml has none.
	Severity string
	// Filter narrows the requests the rule counts (RecordRequest). nil
	// counts every request.
	Filter   *Filter
	counter  *WindowCounter
	cooldown *CooldownState
	shared   *tally // set when all gateways count for the rule together
}

// CooldownState is when a rule last fired. A rule rebuilt from a new config
// (an org's rules are rebuilt on every config push) can share its
// predecessor's state through WithCooldownState, so the rebuild does not
// restart the cooldown.
type CooldownState struct {
	mu        sync.Mutex
	lastFired time.Time
}

// NewCooldownState returns the state of a rule that has never fired.
func NewCooldownState() *CooldownState { return &CooldownState{} }

// claim reports whether a rule with this cooldown may fire at now, and if so
// records now as its last firing. Concurrent callers past the threshold get
// one true per cooldown. admit is asked under the lock, once the cooldown is
// over: when it says no, the rule has not fired.
func (s *CooldownState) claim(now time.Time, cooldown time.Duration, admit func() bool) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if cooldown > 0 && !s.lastFired.IsZero() && now.Sub(s.lastFired) < cooldown {
		return false
	}
	if !admit() {
		return false
	}
	s.lastFired = now
	return true
}

// Alert is the payload sent to channels.
type Alert struct {
	SchemaVersion string    `json:"schema_version"`
	AlertID       string    `json:"alert_id"`
	Name          string    `json:"alert"`
	Rule          string    `json:"rule"`
	Severity      string    `json:"severity,omitempty"`
	Metric        string    `json:"metric"`
	Value         float64   `json:"value"`
	Threshold     float64   `json:"threshold"`
	Condition     string    `json:"condition"`
	Window        string    `json:"window"`
	FiredAt       time.Time `json:"fired_at"`
	Service       string    `json:"service"`
	Org           string    `json:"org"`
	Scope         string    `json:"scope"`
	Dashboard     string    `json:"dashboard_url,omitempty"`
	// Test marks a sample alert sent by a channel test: no rule fired.
	Test bool `json:"test,omitempty"`
	// Filters is the rule's filter: which keys, metadata and status classes
	// it counts, so a receiver can tell whose alert it is.
	Filters *Filter `json:"filters,omitempty"`
}

func newAlertID() string {
	var raw [16]byte
	if _, err := cryptoRand.Read(raw[:]); err != nil {
		return hex.EncodeToString([]byte(time.Now().UTC().Format(time.RFC3339Nano)))
	}
	return hex.EncodeToString(raw[:])
}

func canonicalAlert(alert Alert) Alert {
	if alert.SchemaVersion == "" {
		alert.SchemaVersion = "1"
	}
	if alert.AlertID == "" {
		alert.AlertID = newAlertID()
	}
	if alert.Rule == "" {
		alert.Rule = alert.Name
	}
	if alert.Scope == "" {
		alert.Scope = "gateway"
	}
	return alert
}

func configuredDashboardURL() string {
	base, err := url.Parse(strings.TrimSpace(os.Getenv("AGENTCC_CONSOLE_URL")))
	if err != nil || (base.Scheme != "https" && base.Scheme != "http") ||
		base.Hostname() == "" || base.User != nil || base.RawQuery != "" || base.Fragment != "" {
		return ""
	}
	return strings.TrimRight(base.String(), "/") + "/dashboard/gateway/monitoring"
}

// TestAlert is the sample alert a channel test sends: marked Test, with
// severity info and a zero value, so a receiver can tell it from a real one.
func TestAlert(now time.Time) Alert {
	return Alert{
		SchemaVersion: "1",
		AlertID:       newAlertID(),
		Name:          "Test notification",
		Rule:          "test",
		Severity:      "info",
		Metric:        "test",
		Condition:     ">=",
		Window:        "0s",
		FiredAt:       now,
		Service:       "agentcc-gateway",
		Dashboard:     configuredDashboardURL(),
		Test:          true,
	}
}

// Channel is an alert delivery target.
type Channel interface {
	Send(alert Alert) error
}

// NewOrgChannel builds an organization's channel of type kind that sends
// through client (the guarded egress client). ok is false for an unknown
// type. The alerting plugin and the channel test build channels with it, so
// a test sends exactly as an alert would.
func NewOrgChannel(
	client *http.Client, kind, url string, headers map[string]string, secret ...string,
) (ch Channel, ok bool) {
	key := ""
	if len(secret) > 0 {
		key = secret[0]
	}
	switch kind {
	case "webhook":
		return NewWebhookChannelWithClientAndSecret(client, url, headers, key), true
	case "slack":
		return NewSlackChannelWithClient(client, url), true
	case "teams":
		return NewTeamsChannelWithClient(client, url), true
	case "google_chat":
		return NewGoogleChatChannelWithClient(client, url), true
	case "pagerduty":
		return NewPagerDutyChannelWithClient(client, url, key), true
	case "log":
		return &LogChannel{}, true
	}
	return nil, false
}

// NewManager creates a manager from config.
func NewManager(cfg config.AlertingConfig) *Manager {
	channels := make(map[string]Channel, len(cfg.Channels))
	for _, ch := range cfg.Channels {
		secret := ch.SigningSecret
		if ch.Type == "pagerduty" {
			secret = ch.RoutingKey
		}
		switch ch.Type {
		case "webhook":
			channels[ch.Name] = NewWebhookChannelWithClientAndSecret(
				&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect},
				ch.URL, ch.Headers, secret,
			)
		case "slack":
			channels[ch.Name] = NewSlackChannel(ch.URL)
		case "teams":
			channels[ch.Name] = NewTeamsChannel(ch.URL)
		case "google_chat":
			channels[ch.Name] = NewGoogleChatChannel(ch.URL)
		case "pagerduty":
			channels[ch.Name] = NewPagerDutyChannel(ch.URL, secret)
		case "log":
			channels[ch.Name] = &LogChannel{}
		default:
			slog.Warn("unknown alert channel type", "name", ch.Name, "type", ch.Type)
		}
	}

	rules := make([]*Rule, 0, len(cfg.Rules))
	for _, rc := range cfg.Rules {
		window := rc.Window
		if window == 0 {
			window = time.Minute
		}
		if window < MinWindow {
			slog.Warn("alert rule window is too short; the rule does not run",
				"rule", rc.Name, "window", window.String(), "minimum", MinWindow.String())
			continue
		}
		rules = append(rules, &Rule{
			Name:      rc.Name,
			Metric:    rc.Metric,
			Condition: rc.Condition,
			Threshold: rc.Threshold,
			Window:    window,
			Cooldown:  rc.Cooldown,
			Channels:  rc.Channels,
			counter:   NewWindowCounter(window, 60),
			cooldown:  NewCooldownState(),
		})
	}

	return &Manager{
		rules:        rules,
		channels:     channels,
		dashboardURL: configuredDashboardURL(),
	}
}

// NewManagerWithChannels uses the supplied channels and optional organization ID.
func NewManagerWithChannels(rules []*Rule, channels map[string]Channel, orgID ...string) *Manager {
	m := &Manager{rules: rules, channels: channels, dashboardURL: configuredDashboardURL()}
	if len(orgID) > 0 {
		m.orgID = orgID[0]
	}
	return m
}

// NewRule creates a rule with a fresh window counter.
func NewRule(name, metric, condition string, threshold float64, window, cooldown time.Duration, channels []string) *Rule {
	if window <= 0 {
		window = time.Minute
	}
	return &Rule{
		Name:      name,
		Metric:    metric,
		Condition: condition,
		Threshold: threshold,
		Window:    window,
		Cooldown:  cooldown,
		Channels:  channels,
		counter:   NewWindowCounter(window, 60),
		cooldown:  NewCooldownState(),
	}
}

// WithSeverity sets the severity the rule's alerts carry and returns r.
func (r *Rule) WithSeverity(severity string) *Rule {
	r.Severity = severity
	return r
}

// WithCooldownState makes r read and record its last firing in state, so a
// rule rebuilt from a new config keeps its predecessor's cooldown. A nil
// state is ignored. Returns r.
func (r *Rule) WithCooldownState(state *CooldownState) *Rule {
	if state != nil {
		r.cooldown = state
	}
	return r
}

// KeepCounts makes r go on with prev's counts, so a rule rebuilt from a new
// config does not start from zero. It does so only when both rules count the
// same requests over the same window; the threshold may differ. A nil prev is
// ignored. Returns r.
func (r *Rule) KeepCounts(prev *Rule) *Rule {
	if prev != nil && prev.Metric == r.Metric && prev.Window == r.Window && reflect.DeepEqual(prev.Filter, r.Filter) {
		r.counter = prev.counter
		if r.quiet() {
			r.shared = prev.shared
		}
	}
	return r
}

// WithFilter makes r count only the requests f matches (RecordRequest) and
// returns r. An empty filter counts every request.
func (r *Rule) WithFilter(f *Filter) *Rule {
	if f.Empty() {
		r.Filter = nil
	} else {
		r.Filter = f
	}
	return r
}

// Record adds a value to a metric across all rules that track it.
func (m *Manager) Record(metric string, value float64) {
	for _, r := range m.rules {
		if r.Metric == metric {
			r.counter.Record(value)
		}
	}
}

// RecordRequest adds one request's metric values to the rules that track
// them and whose filter matches req.
func (m *Manager) RecordRequest(req Request, metrics map[string]float64) {
	for _, r := range m.rules {
		value, ok := metrics[r.Metric]
		ok = ok && r.Filter.Matches(req)
		if ok {
			r.counter.Record(value)
		}
		if r.shared != nil {
			if !ok {
				value = 0
			}
			r.shared.add(value)
		}
	}
}

// averagedMetrics are compared by their mean over the window. Every other
// metric is a count or a total and is compared by its sum.
var averagedMetrics = map[string]bool{"latency_avg": true}

// value returns what the rule compares with its threshold. ok is false when
// an averaged metric has no sample in the window: there is no mean to compare.
func (r *Rule) value() (value float64, ok bool) {
	if averagedMetrics[r.Metric] {
		return r.counter.Mean()
	}
	return r.counter.Sum(), true
}

// quiet reports whether r asks for too little: a window without a request
// meets it. Such a rule comes true while nothing is counted, so it is also
// checked on a timer (Sender.EvaluateQuiet) and when a request ends a pause
// (Sender.EvaluatePause), and only over a whole window of counts: until then a
// low count says when the counting began. With ShareCounts neither checks it, but
// Sender.ReportShared does.
func (r *Rule) quiet() bool {
	switch r.Condition {
	case "<", "<=", "==":
		return !averagedMetrics[r.Metric] && conditionMet(0, r.Condition, r.Threshold)
	}
	return false
}

// QuietCondition reports whether a rule on metric with this condition and
// threshold is met by a window without a request.
func QuietCondition(metric, condition string, threshold float64) bool {
	return (&Rule{Metric: metric, Condition: condition, Threshold: threshold}).quiet()
}

// pauseCooldown is r's cooldown where no request limits how often it is checked: a
// rule without one reports a pause once per window.
func (r *Rule) pauseCooldown() time.Duration {
	if r.Cooldown == 0 {
		return r.Window
	}
	return r.Cooldown
}

// delivery is one alert for one of its rule's channels.
type delivery struct {
	name    string // the channel's
	channel Channel
	alert   Alert
}

// send sends the alert and logs a failure.
func (d delivery) send() {
	if err := d.channel.Send(d.alert); err != nil {
		slog.Warn("alert send failed", "channel", d.name, "rule", d.alert.Name, "error", err)
	}
}

// Evaluate checks all rules and sends the alerts of those past their
// threshold, one after another. A request path uses Sender.Evaluate.
func (m *Manager) Evaluate() {
	for _, d := range m.fire(nil, func(string, int) bool { return true }) {
		d.send()
	}
}

// fire checks all rules, or, when paused is set, the quiet ones that it takes,
// and returns the alerts of those past their threshold. admit is asked before a
// rule fires, with its name and its number of sends: a rule it refuses does not
// start its cooldown.
func (m *Manager) fire(paused func(r *Rule) bool, admit func(rule string, sends int) bool) []delivery {
	var due []delivery
	now := time.Now()
	for _, r := range m.rules {
		if r.shared != nil {
			continue
		}
		quiet, cooldown := r.quiet(), r.Cooldown
		if quiet && r.counter.Age() < r.Window {
			continue
		}
		if paused != nil {
			if !quiet || !paused(r) {
				continue
			}
			cooldown = r.pauseCooldown()
		}
		value, ok := r.value()
		if !ok || !conditionMet(value, r.Condition, r.Threshold) {
			continue
		}

		if !r.cooldown.claim(now, cooldown, func() bool { return admit(r.Name, m.sends(r)) }) {
			continue
		}
		due = append(due, m.deliveries(r, value, now)...)
	}
	return due
}

// sends is how many channels an alert of r goes to.
func (m *Manager) sends(r *Rule) int {
	n := 0
	for _, chName := range r.Channels {
		if _, ok := m.channels[chName]; ok {
			n++
		}
	}
	return n
}

// deliveries is the alert of r, which fired at now with value, for its channels.
func (m *Manager) deliveries(r *Rule, value float64, now time.Time) []delivery {
	scope := "gateway"
	if m.orgID != "" {
		scope = "organization"
	}
	alert := Alert{
		SchemaVersion: "1",
		AlertID:       newAlertID(),
		Name:          r.Name,
		Rule:          r.Name,
		Severity:      r.Severity,
		Metric:        r.Metric,
		Value:         value,
		Threshold:     r.Threshold,
		Condition:     r.Condition,
		Window:        r.Window.String(),
		FiredAt:       now,
		Service:       "agentcc-gateway",
		Org:           m.orgID,
		Scope:         scope,
		Dashboard:     m.dashboardURL,
		Filters:       r.Filter,
	}
	var out []delivery
	for _, chName := range r.Channels {
		ch, ok := m.channels[chName]
		if !ok {
			slog.Warn("alert channel not found", "channel", chName, "rule", r.Name)
			continue
		}
		out = append(out, delivery{name: chName, channel: ch, alert: alert})
	}
	return out
}

// RuleCount returns the number of rules.
func (m *Manager) RuleCount() int {
	return len(m.rules)
}

func conditionMet(value float64, condition string, threshold float64) bool {
	switch condition {
	case ">=":
		return value >= threshold
	case ">":
		return value > threshold
	case "<=":
		return value <= threshold
	case "<":
		return value < threshold
	case "==":
		return value == threshold
	default:
		return false
	}
}

// --- Window Counter ---

// WindowCounter is a sliding window counter using a circular buffer.
type WindowCounter struct {
	mu       sync.Mutex
	buckets  []float64
	samples  []int         // values recorded per bucket, for Mean
	interval time.Duration // per-bucket interval
	nBuckets int
	cursor   int
	lastTick time.Time
	since    time.Time // when it began to count
	now      func() time.Time
}

// NewWindowCounter creates a sliding window counter. Its buckets last at
// least 1ns, so a window shorter than nBuckets nanoseconds never makes advance
// divide by zero.
func NewWindowCounter(window time.Duration, nBuckets int) *WindowCounter {
	if nBuckets <= 0 {
		nBuckets = 60
	}
	now := time.Now()
	return &WindowCounter{
		buckets:  make([]float64, nBuckets),
		samples:  make([]int, nBuckets),
		interval: max(window/time.Duration(nBuckets), 1),
		nBuckets: nBuckets,
		lastTick: now,
		since:    now,
		now:      time.Now,
	}
}

// Age is how long the counter has been counting.
func (w *WindowCounter) Age() time.Duration { return w.now().Sub(w.since) }

// Record adds a value to the current bucket.
func (w *WindowCounter) Record(value float64) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.advance()
	w.buckets[w.cursor] += value
	w.samples[w.cursor]++
}

// Sum returns the total across all buckets.
func (w *WindowCounter) Sum() float64 {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.advance()
	var total float64
	for _, v := range w.buckets {
		total += v
	}
	return total
}

// Mean returns the average of the values recorded in the window. ok is false
// when nothing was recorded.
func (w *WindowCounter) Mean() (mean float64, ok bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.advance()
	var total float64
	var n int
	for i, v := range w.buckets {
		total += v
		n += w.samples[i]
	}
	if n == 0 {
		return 0, false
	}
	return total / float64(n), true
}

// advance moves the cursor forward, zeroing stale buckets.
// Snaps lastTick to tick boundary to prevent drift accumulation.
func (w *WindowCounter) advance() {
	ticks := w.now().Sub(w.lastTick) / w.interval
	if ticks <= 0 {
		return
	}
	// After a pause longer than the window every bucket is stale, once.
	for range min(ticks, time.Duration(w.nBuckets)) {
		w.cursor = (w.cursor + 1) % w.nBuckets
		w.buckets[w.cursor] = 0
		w.samples[w.cursor] = 0
	}
	// Snap to tick boundary instead of using wall clock to prevent drift.
	w.lastTick = w.lastTick.Add(ticks * w.interval)
}

// --- Channels ---

// WebhookChannel sends alerts via HTTP POST.
type WebhookChannel struct {
	url     string
	headers map[string]string
	secret  string
	client  *http.Client
}

// ChannelTimeout bounds one alert delivery.
const ChannelTimeout = 10 * time.Second

// NewWebhookChannel creates a webhook alert channel with a plain client. The
// operator's config.yaml channels (NewManager) use it. An organization's
// channels go through the guarded egress dialer instead
// (NewWebhookChannelWithClient), so an org-set URL cannot reach the
// operator's internal network.
func NewWebhookChannel(url string, headers map[string]string) *WebhookChannel {
	return NewWebhookChannelWithClient(&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect}, url, headers)
}

// NewWebhookChannelWithSecret creates an operator webhook with signing enabled.
func NewWebhookChannelWithSecret(url string, headers map[string]string, secret string) *WebhookChannel {
	return NewWebhookChannelWithClientAndSecret(
		&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect},
		url, headers, secret,
	)
}

// UseTransport sends the channel's requests through rt.
func (c *WebhookChannel) UseTransport(rt http.RoundTripper) { c.client.Transport = rt }

// NewWebhookChannelWithClient creates a webhook alert channel that sends
// through client, so a caller can give it the guarded egress client.
func NewWebhookChannelWithClient(client *http.Client, url string, headers map[string]string) *WebhookChannel {
	return NewWebhookChannelWithClientAndSecret(client, url, headers, "")
}

// NewWebhookChannelWithClientAndSecret creates a generic webhook channel. The
// secret is used only to produce the signature headers and is never logged.
func NewWebhookChannelWithClientAndSecret(
	client *http.Client, url string, headers map[string]string, secret string,
) *WebhookChannel {
	return &WebhookChannel{
		url:     url,
		headers: headers,
		secret:  secret,
		client:  client,
	}
}

func (c *WebhookChannel) Send(alert Alert) error {
	_, err := c.Deliver(alert)
	return err
}

// Deliver sends alert and returns the HTTP status the destination answered
// (0 when no answer came) and, for a failed send, why.
func (c *WebhookChannel) Deliver(alert Alert) (int, error) {
	alert = canonicalAlert(alert)
	body, err := json.Marshal(alert)
	if err != nil {
		return 0, fmt.Errorf("marshal alert: %w", err)
	}
	return sendJSONWithSecret(c.client, c.url, "webhook", body, c.headers, c.secret, alert.AlertID)
}

// sendJSON posts a JSON payload through the supplied client. All webhook-like
// channels use this path so timeout, redirect and status handling stay aligned.
func sendJSON(client *http.Client, destination, kind string, body []byte, headers map[string]string) (int, error) {
	return sendJSONWithSecret(client, destination, kind, body, headers, "", "")
}

func sendJSONWithSecret(
	client *http.Client, destination, kind string, body []byte,
	headers map[string]string, secret, alertID string, redactions ...string,
) (int, error) {
	if kind == "google_chat" || kind == "pagerduty" || secret != "" {
		if err := validateHTTPSURL(destination); err != nil {
			return 0, err
		}
	}
	for attempt := 0; attempt < 3; attempt++ {
		status, err := sendJSONAttempt(client, destination, kind, body, headers, secret, alertID, redactions)
		if err == nil || !retryableDelivery(status, err) || attempt == 2 {
			return status, err
		}
		time.Sleep(time.Duration(100*(1<<attempt)) * time.Millisecond)
	}
	return 0, errors.New("delivery attempts exhausted")
}

func sendJSONAttempt(
	client *http.Client, destination, kind string, body []byte,
	headers map[string]string, secret, alertID string, redactions []string,
) (int, error) {
	req, err := http.NewRequest("POST", destination, bytes.NewReader(body))
	if err != nil {
		return 0, fmt.Errorf("create request: %w", withoutURL(err))
	}
	req.Header.Set("Content-Type", "application/json")
	for key, value := range headers {
		req.Header.Set(key, value)
	}
	if secret != "" {
		timestamp := strconv.FormatInt(time.Now().Unix(), 10)
		mac := hmac.New(sha256.New, []byte(secret))
		_, _ = mac.Write([]byte(alertID + "." + timestamp + "."))
		_, _ = mac.Write(body)
		req.Header.Set("X-Alert-ID", alertID)
		req.Header.Set("X-Signature-ID", alertID)
		req.Header.Set("X-Signature-Timestamp", timestamp)
		req.Header.Set("X-Signature-256", "sha256="+hex.EncodeToString(mac.Sum(nil)))
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, fmt.Errorf("send %s: %w", kind, withoutURL(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode >= http.StatusBadRequest {
		return resp.StatusCode, &StatusError{
			Kind:   kind,
			Status: resp.StatusCode,
			Body:   redactDeliveryText(readSnippet(resp.Body), secret, headers, redactions...),
		}
	}
	return resp.StatusCode, nil
}

func retryableDelivery(status int, err error) bool {
	if err == nil {
		return status == http.StatusTooManyRequests || status >= http.StatusInternalServerError
	}
	var statusErr *StatusError
	if errors.As(err, &statusErr) {
		return statusErr.Status == http.StatusTooManyRequests ||
			statusErr.Status >= http.StatusInternalServerError
	}
	return status == 0
}

func validateHTTPSURL(raw string) error {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Scheme != "https" || parsed.Host == "" || parsed.User != nil {
		return errors.New("alert webhook URL must use https")
	}
	return nil
}

// StatusError is a destination that answered with an HTTP error status.
// Body is the start of its answer, as printable text.
type StatusError struct {
	Kind   string
	Status int
	Body   string
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("%s returned %d", e.Kind, e.Status)
}

// snippetBytes bounds how much of a destination's error answer is kept.
const snippetBytes = 300

// readSnippet reads the start of an error answer, with control characters
// replaced by spaces.
func readSnippet(body io.Reader) string {
	raw, _ := io.ReadAll(io.LimitReader(body, snippetBytes))
	text := strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, string(raw))
	return strings.TrimSpace(text)
}

func redactDeliveryText(text, secret string, headers map[string]string, redactions ...string) string {
	values := make([]string, 0, len(headers)+1+len(redactions))
	if secret != "" {
		values = append(values, secret)
	}
	for _, value := range headers {
		if value != "" {
			values = append(values, value)
		}
	}
	values = append(values, redactions...)
	for _, value := range values {
		text = strings.ReplaceAll(text, value, "[REDACTED]")
	}
	return text
}

// withoutURL drops the request URL from a client error: a webhook URL can
// carry its secret in the path or the query, and the error can reach the
// people who test the channel.
func withoutURL(err error) error {
	var ue *url.Error
	if errors.As(err, &ue) {
		return ue.Err
	}
	return err
}

// Deliverer is a channel that reports the HTTP status of a delivery.
type Deliverer interface {
	Deliver(alert Alert) (int, error)
}

// Deliver sends alert through ch and returns the HTTP status (0 for a
// channel with no HTTP answer, such as the log channel) and the error.
func Deliver(ch Channel, alert Alert) (int, error) {
	if d, ok := ch.(Deliverer); ok {
		return d.Deliver(alert)
	}
	return 0, ch.Send(alert)
}

// SlackChannel sends alerts to a Slack webhook.
type SlackChannel struct {
	url    string
	client *http.Client
}

// NewSlackChannel creates a Slack alert channel with a plain client (the
// operator's config.yaml channels). An organization's channels use the
// guarded egress client through NewSlackChannelWithClient.
func NewSlackChannel(url string) *SlackChannel {
	return NewSlackChannelWithClient(&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect}, url)
}

// UseTransport sends the channel's requests through rt.
func (c *SlackChannel) UseTransport(rt http.RoundTripper) { c.client.Transport = rt }

// NewSlackChannelWithClient creates a Slack alert channel that sends through
// client.
func NewSlackChannelWithClient(client *http.Client, url string) *SlackChannel {
	return &SlackChannel{
		url:    url,
		client: client,
	}
}

// slackEmoji marks a Slack alert by its severity.
var slackEmoji = map[string]string{
	"info":     ":information_source:",
	"warning":  ":warning:",
	"critical": ":rotating_light:",
}

// slackText is the Slack message for alert: its severity (when the rule has
// one), the metric against the threshold, the window and when it fired.
func slackText(alert Alert) string {
	if alert.Test {
		return fmt.Sprintf(":white_check_mark: *Test notification* from %s\nThis channel is set up. No alert rule fired. | Sent: %s",
			alert.Service, alert.FiredAt.Format(time.RFC3339))
	}
	emoji := ":rotating_light:"
	severity := ""
	if alert.Severity != "" {
		if e, ok := slackEmoji[alert.Severity]; ok {
			emoji = e
		}
		severity = fmt.Sprintf("\nSeverity: %s", alert.Severity)
	}
	return fmt.Sprintf("%s *Alert: %s*%s\nMetric: `%s` = %.2f (threshold: %s %.2f)\nWindow: %s | Fired: %s%s",
		emoji, alert.Name, severity, alert.Metric, alert.Value, alert.Condition, alert.Threshold, alert.Window, alert.FiredAt.Format(time.RFC3339), filterText(alert.Filters))
}

// filterText is the Slack line naming the requests a filtered rule counts,
// or "" for a rule that counts every request.
func filterText(f *Filter) string {
	if f.Empty() {
		return ""
	}
	parts := make([]string, 0, 3)
	if len(f.APIKeys) > 0 {
		parts = append(parts, "keys "+strings.Join(f.APIKeys, ", "))
	}
	names := make([]string, 0, len(f.Metadata))
	for name := range f.Metadata {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		if values := f.Metadata[name]; len(values) > 0 {
			parts = append(parts, name+" "+strings.Join(values, ", "))
		}
	}
	if len(f.StatusClasses) > 0 {
		parts = append(parts, "status "+strings.Join(f.StatusClasses, ", "))
	}
	return "\nFilter: " + strings.Join(parts, " | ")
}

func (c *SlackChannel) Send(alert Alert) error {
	_, err := c.Deliver(alert)
	return err
}

// Deliver sends alert to Slack and returns the HTTP status Slack answered (0
// when no answer came) and, for a failed send, why.
func (c *SlackChannel) Deliver(alert Alert) (int, error) {
	payload := map[string]string{"text": slackText(alert)}
	body, err := json.Marshal(payload)
	if err != nil {
		return 0, fmt.Errorf("marshal slack payload: %w", err)
	}
	return sendJSON(c.client, c.url, "slack", body, nil)
}

// TeamsChannel sends alerts to a Microsoft Teams Workflows webhook.
type TeamsChannel struct {
	url    string
	client *http.Client
}

// NewTeamsChannel creates a Teams alert channel with a plain client.
func NewTeamsChannel(url string) *TeamsChannel {
	return NewTeamsChannelWithClient(&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect}, url)
}

// NewTeamsChannelWithClient creates a Teams channel using client. Organization
// channels pass the guarded egress client here.
func NewTeamsChannelWithClient(client *http.Client, url string) *TeamsChannel {
	return &TeamsChannel{url: url, client: client}
}

// UseTransport sends the channel's requests through rt.
func (c *TeamsChannel) UseTransport(rt http.RoundTripper) { c.client.Transport = rt }

func (c *TeamsChannel) Send(alert Alert) error {
	_, err := c.Deliver(alert)
	return err
}

// Deliver sends an Adaptive Card in the Teams Workflows message envelope.
func (c *TeamsChannel) Deliver(alert Alert) (int, error) {
	if err := validateTeamsURL(c.url); err != nil {
		return 0, err
	}
	body, err := json.Marshal(teamsPayload(alert))
	if err != nil {
		return 0, fmt.Errorf("marshal teams payload: %w", err)
	}
	return sendJSON(c.client, c.url, "teams", body, nil)
}

func validateTeamsURL(raw string) error {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Scheme != "https" || parsed.Host == "" || parsed.User != nil {
		return errors.New("teams webhook URL must use https")
	}
	return nil
}

func teamsPayload(alert Alert) map[string]interface{} {
	facts := []map[string]string{
		{"title": "Metric", "value": alert.Metric},
		{"title": "Value", "value": fmt.Sprintf("%.2f", alert.Value)},
		{"title": "Condition", "value": alert.Condition},
		{"title": "Threshold", "value": fmt.Sprintf("%.2f", alert.Threshold)},
		{"title": "Window", "value": alert.Window},
		{"title": "Fired", "value": alert.FiredAt.Format(time.RFC3339)},
		{"title": "Service", "value": alert.Service},
	}
	if alert.Severity != "" {
		facts = append(facts, map[string]string{"title": "Severity", "value": alert.Severity})
	}
	return map[string]interface{}{
		"type": "message",
		"attachments": []map[string]interface{}{{
			"contentType": "application/vnd.microsoft.card.adaptive",
			"content": map[string]interface{}{
				"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
				"type":    "AdaptiveCard",
				"version": "1.4",
				"body": []map[string]interface{}{
					{"type": "TextBlock", "size": "Medium", "weight": "Bolder", "text": alert.Name},
					{"type": "FactSet", "facts": facts},
				},
			},
		}},
	}
}

// GoogleChatChannel sends a card to a Google Chat incoming webhook.
type GoogleChatChannel struct {
	url    string
	client *http.Client
}

func NewGoogleChatChannel(url string) *GoogleChatChannel {
	return NewGoogleChatChannelWithClient(
		&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect}, url,
	)
}

func NewGoogleChatChannelWithClient(client *http.Client, url string) *GoogleChatChannel {
	return &GoogleChatChannel{url: url, client: client}
}

func (c *GoogleChatChannel) UseTransport(rt http.RoundTripper) { c.client.Transport = rt }

func (c *GoogleChatChannel) Send(alert Alert) error {
	_, err := c.Deliver(alert)
	return err
}

func (c *GoogleChatChannel) Deliver(alert Alert) (int, error) {
	alert = canonicalAlert(alert)
	body, err := json.Marshal(googleChatPayload(alert))
	if err != nil {
		return 0, fmt.Errorf("marshal google chat payload: %w", err)
	}
	return sendJSON(c.client, c.url, "google_chat", body, nil)
}

func googleChatPayload(alert Alert) map[string]any {
	text := fmt.Sprintf("%s = %.2f (threshold %s %.2f)\nWindow: %s",
		alert.Metric, alert.Value, alert.Condition, alert.Threshold, alert.Window)
	widgets := []map[string]any{{"textParagraph": map[string]string{"text": text}}}
	card := map[string]any{
		"header":   map[string]string{"title": alert.Name, "subtitle": alert.Service},
		"sections": []map[string]any{{"widgets": widgets}},
	}
	return map[string]any{
		"cardsV2": []map[string]any{{"cardId": alert.AlertID, "card": card}},
	}
}

// PagerDutyChannel sends PagerDuty Events API v2 trigger events.
type PagerDutyChannel struct {
	url    string
	key    string
	client *http.Client
}

func NewPagerDutyChannel(url, key string) *PagerDutyChannel {
	return NewPagerDutyChannelWithClient(
		&http.Client{Timeout: ChannelTimeout, CheckRedirect: netguard.RefuseRedirect}, url, key,
	)
}

func NewPagerDutyChannelWithClient(client *http.Client, url, key string) *PagerDutyChannel {
	return &PagerDutyChannel{url: url, key: key, client: client}
}

func (c *PagerDutyChannel) UseTransport(rt http.RoundTripper) { c.client.Transport = rt }

func (c *PagerDutyChannel) Send(alert Alert) error {
	_, err := c.Deliver(alert)
	return err
}

func (c *PagerDutyChannel) Deliver(alert Alert) (int, error) {
	if strings.TrimSpace(c.key) == "" {
		return 0, errors.New("pagerduty routing key is required")
	}
	alert = canonicalAlert(alert)
	body, err := json.Marshal(map[string]interface{}{
		"routing_key":  c.key,
		"event_action": "trigger",
		"dedup_key":    alert.AlertID,
		"payload": map[string]interface{}{
			"summary":        fmt.Sprintf("%s: %s", alert.Service, alert.Name),
			"source":         alert.Service,
			"severity":       pagerDutySeverity(alert.Severity),
			"timestamp":      alert.FiredAt.UTC().Format(time.RFC3339),
			"custom_details": alert,
		},
	})
	if err != nil {
		return 0, fmt.Errorf("marshal pagerduty payload: %w", err)
	}
	return sendJSONWithSecret(c.client, c.url, "pagerduty", body, nil, "", "", c.key)
}

func pagerDutySeverity(value string) string {
	switch value {
	case "info", "warning", "critical", "error":
		return value
	default:
		return "warning"
	}
}

// LogChannel writes alerts to structured log output.
type LogChannel struct{}

func (c *LogChannel) Send(alert Alert) error {
	slog.Warn("alert fired",
		"alert", alert.Name,
		"severity", alert.Severity,
		"metric", alert.Metric,
		"value", alert.Value,
		"threshold", alert.Threshold,
		"condition", alert.Condition,
		"window", alert.Window,
		"test", alert.Test,
	)
	return nil
}
