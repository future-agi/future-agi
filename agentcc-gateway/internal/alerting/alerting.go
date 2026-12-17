package alerting

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// Manager holds alert rules and channels.
type Manager struct {
	rules    []*Rule
	channels map[string]Channel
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
// one true per cooldown.
func (s *CooldownState) claim(now time.Time, cooldown time.Duration) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if cooldown > 0 && !s.lastFired.IsZero() && now.Sub(s.lastFired) < cooldown {
		return false
	}
	s.lastFired = now
	return true
}

// Alert is the payload sent to channels.
type Alert struct {
	Name      string    `json:"alert"`
	Severity  string    `json:"severity,omitempty"`
	Metric    string    `json:"metric"`
	Value     float64   `json:"value"`
	Threshold float64   `json:"threshold"`
	Condition string    `json:"condition"`
	Window    string    `json:"window"`
	FiredAt   time.Time `json:"fired_at"`
	Service   string    `json:"service"`
	// Filters is the rule's filter: which keys, metadata and status classes
	// it counts, so a receiver can tell whose alert it is.
	Filters *Filter `json:"filters,omitempty"`
}

// Channel is an alert delivery target.
type Channel interface {
	Send(alert Alert) error
}

// NewManager creates a manager from config.
func NewManager(cfg config.AlertingConfig) *Manager {
	channels := make(map[string]Channel, len(cfg.Channels))
	for _, ch := range cfg.Channels {
		switch ch.Type {
		case "webhook":
			channels[ch.Name] = NewWebhookChannel(ch.URL, ch.Headers)
		case "slack":
			channels[ch.Name] = NewSlackChannel(ch.URL)
		case "log":
			channels[ch.Name] = &LogChannel{}
		default:
			slog.Warn("unknown alert channel type", "name", ch.Name, "type", ch.Type)
		}
	}

	rules := make([]*Rule, 0, len(cfg.Rules))
	for _, rc := range cfg.Rules {
		window := rc.Window
		if window <= 0 {
			window = time.Minute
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
		rules:    rules,
		channels: channels,
	}
}

// NewManagerWithChannels creates a manager with injected channels (for testing).
func NewManagerWithChannels(rules []*Rule, channels map[string]Channel) *Manager {
	return &Manager{rules: rules, channels: channels}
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
		if !ok || !r.Filter.Matches(req) {
			continue
		}
		r.counter.Record(value)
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

// Evaluate checks all rules and fires alerts if thresholds are exceeded.
func (m *Manager) Evaluate() {
	now := time.Now()
	for _, r := range m.rules {
		value, ok := r.value()
		if !ok || !conditionMet(value, r.Condition, r.Threshold) {
			continue
		}

		if !r.cooldown.claim(now, r.Cooldown) {
			continue
		}

		alert := Alert{
			Name:      r.Name,
			Severity:  r.Severity,
			Metric:    r.Metric,
			Value:     value,
			Threshold: r.Threshold,
			Condition: r.Condition,
			Window:    r.Window.String(),
			FiredAt:   now,
			Service:   "agentcc-gateway",
			Filters:   r.Filter,
		}

		for _, chName := range r.Channels {
			ch, ok := m.channels[chName]
			if !ok {
				slog.Warn("alert channel not found", "channel", chName, "rule", r.Name)
				continue
			}
			if err := ch.Send(alert); err != nil {
				slog.Warn("alert send failed", "channel", chName, "rule", r.Name, "error", err)
			}
		}
	}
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
}

// NewWindowCounter creates a sliding window counter.
func NewWindowCounter(window time.Duration, nBuckets int) *WindowCounter {
	if nBuckets <= 0 {
		nBuckets = 60
	}
	return &WindowCounter{
		buckets:  make([]float64, nBuckets),
		samples:  make([]int, nBuckets),
		interval: window / time.Duration(nBuckets),
		nBuckets: nBuckets,
		lastTick: time.Now(),
	}
}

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
	now := time.Now()
	elapsed := now.Sub(w.lastTick)
	ticks := int(elapsed / w.interval)
	if ticks <= 0 {
		return
	}
	if ticks > w.nBuckets {
		ticks = w.nBuckets
	}
	for i := 0; i < ticks; i++ {
		w.cursor = (w.cursor + 1) % w.nBuckets
		w.buckets[w.cursor] = 0
		w.samples[w.cursor] = 0
	}
	// Snap to tick boundary instead of using wall clock to prevent drift.
	w.lastTick = w.lastTick.Add(time.Duration(ticks) * w.interval)
}

// --- Channels ---

// WebhookChannel sends alerts via HTTP POST.
type WebhookChannel struct {
	url     string
	headers map[string]string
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

// UseTransport sends the channel's requests through rt.
func (c *WebhookChannel) UseTransport(rt http.RoundTripper) { c.client.Transport = rt }

// NewWebhookChannelWithClient creates a webhook alert channel that sends
// through client, so a caller can give it the guarded egress client.
func NewWebhookChannelWithClient(client *http.Client, url string, headers map[string]string) *WebhookChannel {
	return &WebhookChannel{
		url:     url,
		headers: headers,
		client:  client,
	}
}

func (c *WebhookChannel) Send(alert Alert) error {
	body, err := json.Marshal(alert)
	if err != nil {
		return fmt.Errorf("marshal alert: %w", err)
	}
	req, err := http.NewRequest("POST", c.url, bytes.NewReader(body))
	if err != nil {
		return fmt.Errorf("create request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range c.headers {
		req.Header.Set(k, v)
	}
	resp, err := c.client.Do(req)
	if err != nil {
		return fmt.Errorf("send webhook: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("webhook returned %d", resp.StatusCode)
	}
	return nil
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
	text := slackText(alert)

	payload := map[string]string{"text": text}
	body, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("marshal slack payload: %w", err)
	}

	resp, err := c.client.Post(c.url, "application/json", bytes.NewReader(body))
	if err != nil {
		return fmt.Errorf("send slack: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("slack returned %d", resp.StatusCode)
	}
	return nil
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
	)
	return nil
}
