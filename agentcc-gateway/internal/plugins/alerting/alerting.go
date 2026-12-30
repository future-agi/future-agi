package alerting

import (
	"context"
	"errors"
	"log/slog"
	"runtime/debug"
	"slices"
	"strconv"
	"sync"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Plugin is a pipeline plugin that records metrics and evaluates alert rules.
type Plugin struct {
	manager     *alertpkg.Manager
	enabled     bool
	tenantStore *tenant.Store
	// dialer guards the egress of an organization's own alert channels: an
	// org-set webhook or slack URL is dialled through it, so a loopback,
	// private or metadata address is refused unless the operator listed it.
	// nil is the guard with no
	// exceptions.
	dialer      *egress.Dialer
	orgManagers sync.Map // orgID -> *alertpkg.Manager (lazily built per-org managers)
	// orgRules keeps each org rule's last firing and its counts across manager
	// rebuilds: every org config push (whichever section changed) drops the
	// org's manager. A rule rebuilt with a fresh state would fire again inside
	// its cooldown, and count again from zero.
	orgRules sync.Map // orgID -> *orgRules
	// sender sends every alert in the background: the engine waits for this
	// plugin before the request ends, so a slow channel would hold it up.
	sender *alertpkg.Sender
	// stopQuiet ends the timer of WatchQuiet, and quietEnded is closed after its
	// last check. Both are nil when there is no timer.
	stopQuiet  func()
	quietEnded chan struct{}
	inProgress requestsInProgress
	// shared is set when all gateways count together for the rules for too
	// little traffic (WatchShared).
	shared *sharedCounts
}

// orgRules is what one org's rules hand on when they are rebuilt, keyed by rule
// name (and its occurrence, for two rules of one name).
type orgRules struct {
	mu     sync.Mutex
	byRule map[string]*ruleState
}

type ruleState struct {
	cooldown *alertpkg.CooldownState
	rule     *alertpkg.Rule // the rule built last; its counts go on. nil when there is none.
}

// New creates a new alerting plugin. dialer guards an organization's own
// alert channels; the operator's global channels (manager) are built from
// config.yaml and keep a plain client.
func New(manager *alertpkg.Manager, enabled bool, tenantStore *tenant.Store, dialer *egress.Dialer) *Plugin {
	return &Plugin{
		manager:     manager,
		enabled:     enabled,
		tenantStore: tenantStore,
		dialer:      dialer,
		sender:      alertpkg.NewSender(),
		inProgress: requestsInProgress{
			since: time.Now(), byOrg: map[string]traffic{}, begun: map[*models.RequestContext]*begunRequest{},
			seen: map[string]bool{},
		},
	}
}

// Close takes no more alerts and waits, until ctx ends, for the sends that are
// running. It returns how many had not ended by then.
func (p *Plugin) Close(ctx context.Context) (unsent int) {
	p.StopQuiet()
	p.leaveShared(ctx)
	return p.sender.Close(ctx)
}

// QuietInterval is how often WatchQuiet checks the rules for too little
// traffic.
const QuietInterval = 10 * time.Second

// WatchQuiet checks the rules for too little traffic every interval until
// StopQuiet or Close: no request ends while they come true. Only for the one
// gateway of an install: it counts its own requests, so one of several would
// report the traffic that went to the others as missing (they use WatchShared).
// Call it once, before the first request.
func (p *Plugin) WatchQuiet(interval time.Duration) {
	stop, ended := make(chan struct{}), make(chan struct{})
	p.stopQuiet, p.quietEnded = sync.OnceFunc(func() { close(stop) }), ended
	go func() {
		defer close(ended)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-stop:
				return
			case <-ticker.C:
				p.checkQuiet()
			}
		}
	}()
}

// StopQuiet ends the checks of WatchQuiet and WatchShared and waits for the last
// one. A gateway that is stopping gets no requests, and that is no pause to
// report.
func (p *Plugin) StopQuiet() {
	p.stopSharedChecks()
	if p.stopQuiet != nil {
		p.stopQuiet()
		<-p.quietEnded
	}
}

// WatchesQuiet reports whether the timer of WatchQuiet runs.
func (p *Plugin) WatchesQuiet() bool {
	return running(p.quietEnded)
}

// running reports whether a timer's ended is there and not closed.
func running(ended chan struct{}) bool {
	if ended == nil {
		return false
	}
	select {
	case <-ended:
		return false
	default:
		return true
	}
}

// requestsInProgress knows which requests began and have not ended, and since
// when an org has none. A rule counts a request only when it ends, so without
// this a request longer than the rule's window reads as no traffic.
type requestsInProgress struct {
	mu    sync.Mutex
	since time.Time          // no request is known from before
	byOrg map[string]traffic // "" is every request
	begun map[*models.RequestContext]*begunRequest
	seen  map[string]bool // had a request since takeSeen
}

type traffic struct {
	running int
	idle    time.Time // when the last request ended, while none runs
}

// pauses is how long there was no request before one began: of all, and of its
// org. 0 while another one was running.
type pauses struct{ all, org time.Duration }

type begunRequest struct {
	orgID string
	stop  func() bool // of the wait for the end of its context
}

// begin counts rc until end, or until ctx ends: a request that never reaches
// end does not count for ever, so one whose ctx never ends is not counted. It
// returns the pauses that rc ends.
func (q *requestsInProgress) begin(ctx context.Context, rc *models.RequestContext) pauses {
	r := &begunRequest{orgID: rc.Metadata[tenant.MetadataKeyOrgID]}
	q.mu.Lock()
	defer q.mu.Unlock()
	q.remove(rc, q.begun[rc])
	ended := q.pausesUntil(r.orgID, time.Now())
	if ctx.Done() == nil {
		q.add(r.orgID, 0)
		return ended
	}
	q.begun[rc] = r
	q.add(r.orgID, 1)
	r.stop = context.AfterFunc(ctx, func() {
		q.mu.Lock()
		defer q.mu.Unlock()
		q.remove(rc, r)
	})
	return ended
}

// end takes rc out. A request that is not in, because it was refused before it
// came to begin or its context has ended, is traffic from its start until now:
// it returns the pauses that such a request ended.
func (q *requestsInProgress) end(rc *models.RequestContext) pauses {
	q.mu.Lock()
	defer q.mu.Unlock()
	if r := q.begun[rc]; r != nil {
		r.stop()
		q.remove(rc, r)
		return pauses{}
	}
	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	ended := q.pausesUntil(orgID, rc.StartTime)
	q.add(orgID, 0)
	return ended
}

func (q *requestsInProgress) any(orgID string) bool {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.byOrg[orgID].running > 0
}

// pausesUntil is how long there was no request before now. The caller holds the
// lock.
func (q *requestsInProgress) pausesUntil(orgID string, now time.Time) pauses {
	pause := func(id string) time.Duration {
		t, known := q.byOrg[id]
		switch {
		case !known:
			return now.Sub(q.since)
		case t.running > 0:
			return 0
		}
		return now.Sub(t.idle)
	}
	return pauses{all: pause(""), org: pause(orgID)}
}

// remove takes r out if rc still stands for it. The caller holds the lock.
func (q *requestsInProgress) remove(rc *models.RequestContext, r *begunRequest) {
	if r != nil && q.begun[rc] == r {
		delete(q.begun, rc)
		q.add(r.orgID, -1)
	}
}

// add changes how many run, and notes the time when none is left. The caller
// holds the lock.
func (q *requestsInProgress) add(orgID string, n int) {
	for _, id := range slices.Compact([]string{"", orgID}) {
		t := q.byOrg[id]
		if t.running += n; t.running == 0 {
			t.idle = time.Now()
		}
		q.byOrg[id] = t
		q.seen[id] = true
	}
}

// takeSeen reports whether orgID had a request in progress since the last call.
func (q *requestsInProgress) takeSeen(orgID string) bool {
	q.mu.Lock()
	defer q.mu.Unlock()
	seen := q.seen[orgID] || q.byOrg[orgID].running > 0
	delete(q.seen, orgID)
	return seen
}

// putSeen takes back takeSeen.
func (q *requestsInProgress) putSeen(orgID string) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.seen[orgID] = true
}

// reportPauses sends the alerts of the quiet rules for the pauses that rc ends.
func (p *Plugin) reportPauses(rc *models.RequestContext, ended pauses) {
	if p.enabled && p.manager != nil {
		p.sender.EvaluatePause("", p.manager, ended.all)
	}
	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	if p.tenantStore == nil || orgID == "" {
		return
	}
	if cfg := p.tenantStore.Get(orgID); cfg != nil && hasQuietRule(cfg.Alerting) {
		p.sender.EvaluatePause(orgID, p.getOrgManager(orgID, cfg.Alerting), ended.org)
	}
}

// checkQuiet sends the alerts of the quiet rules that are true now. It builds
// the rules of an org that sent no request yet: its silence counts too. An org
// with a request in progress has traffic.
func (p *Plugin) checkQuiet() {
	defer func() {
		if r := recover(); r != nil {
			slog.Error("alert check panicked", "panic", r, "stack", string(debug.Stack()))
		}
	}()
	if p.enabled && p.manager != nil && !p.inProgress.any("") {
		p.sender.EvaluateQuiet("", p.manager)
	}
	if p.tenantStore == nil {
		return
	}
	for orgID := range p.tenantStore.GetAll() {
		// Read again: a save since the list was made has its own rules.
		cfg := p.tenantStore.Get(orgID)
		if cfg != nil && hasQuietRule(cfg.Alerting) && !p.inProgress.any(orgID) {
			p.sender.EvaluateQuiet(orgID, p.getOrgManager(orgID, cfg.Alerting))
		}
	}
}

func hasQuietRule(cfg *tenant.AlertingConfig) bool {
	return cfg != nil && cfg.Enabled && slices.ContainsFunc(cfg.Rules, func(r *tenant.AlertRuleConfig) bool {
		return r != nil && alertpkg.QuietCondition(r.Metric, r.Condition, r.Threshold)
	})
}

// Dropped returns how many times an alert was dropped.
func (p *Plugin) Dropped() int64 {
	if p == nil {
		return 0
	}
	return p.sender.Dropped()
}

// Sent returns successful background channel deliveries.
func (p *Plugin) Sent() int64 {
	if p == nil || p.sender == nil {
		return 0
	}
	return p.sender.Sent()
}

// Failed returns failed background channel deliveries.
func (p *Plugin) Failed() int64 {
	if p == nil || p.sender == nil {
		return 0
	}
	return p.sender.Failed()
}

// Dialer is the guarded egress dialer the plugin sends an organization's
// alerts through, so a channel test can send through the very same one.
func (p *Plugin) Dialer() *egress.Dialer {
	if p == nil {
		return nil
	}
	return p.dialer
}

// Sender returns the plugin's background alert sender so other alert
// producers (such as spend anomaly alerts) share its concurrency bounds,
// panic recovery, and graceful shutdown drain.
func (p *Plugin) Sender() *alertpkg.Sender {
	if p == nil {
		return nil
	}
	return p.sender
}

func (p *Plugin) Name() string         { return "alerting" }
func (p *Plugin) Priority() int        { return 997 }
func (p *Plugin) IsPostParallel() bool { return true } // Metrics recording, safe to parallelize.

// ProcessRequest notes the request as in progress and reports the pause before
// it.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.reportPauses(rc, p.inProgress.begin(ctx, rc))
	return pipeline.ResultContinue()
}

// ProcessResponse records request metrics and evaluates alert rules (global + per-org).
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.reportPauses(rc, p.inProgress.end(rc))
	// Collect metrics once.
	metrics := p.collectMetrics(rc)

	// Global alerting.
	if p.enabled && p.manager != nil {
		p.manager.RecordRequest(requestFacts(rc), metrics)
		p.sender.Evaluate("", p.manager)
	}

	// Per-org alerting.
	if p.tenantStore != nil {
		orgID := rc.Metadata[tenant.MetadataKeyOrgID]
		if orgID != "" {
			orgCfg := p.tenantStore.Get(orgID)
			if orgCfg != nil && orgCfg.Alerting != nil && orgCfg.Alerting.Enabled {
				orgMgr := p.getOrgManager(orgID, orgCfg.Alerting)
				if orgMgr != nil {
					orgMgr.RecordRequest(requestFacts(rc), metrics)
					p.sender.Evaluate(orgID, orgMgr)
				}
			} else {
				p.dropCounts(orgID)
			}
		}
	}

	return pipeline.ResultContinue()
}

// InvalidateOrg removes the cached per-org manager so updated config is rebuilt.
func (p *Plugin) InvalidateOrg(orgID string) {
	if p == nil || orgID == "" {
		return
	}
	p.orgManagers.Delete(orgID)
}

// collectMetrics gathers metric values from the request context.
func (p *Plugin) collectMetrics(rc *models.RequestContext) map[string]float64 {
	metrics := make(map[string]float64, 5)

	metrics["request_count"] = 1

	if len(rc.Errors) > 0 {
		metrics["error_count"] = 1
	}

	if usage := rc.UsageForAccounting(); usage != nil {
		total := usage.PromptTokens + usage.CompletionTokens
		if total > 0 {
			metrics["tokens_total"] = float64(total)
		}
	}

	if costStr, ok := rc.Metadata["cost"]; ok {
		if cost, err := strconv.ParseFloat(costStr, 64); err == nil && cost > 0 {
			metrics["cost_total"] = cost
		}
	}

	metrics["latency_avg"] = float64(rc.Elapsed().Milliseconds())

	return metrics
}

// requestFacts is what an org rule's filter reads from the request: its
// gateway key, its metadata (x-agentcc-metadata included) and, when it
// failed, its status class.
func requestFacts(rc *models.RequestContext) alertpkg.Request {
	return alertpkg.Request{
		KeyID:       rc.Metadata["auth_key_id"],
		KeyName:     rc.Metadata["auth_key_name"],
		Metadata:    rc.Metadata,
		StatusClass: statusClass(rc),
	}
}

// statusClass is the class of the request's last error: provider when a
// provider answered with an error (or badly, or not at all), else 4xx or
// 5xx by the status the gateway answered with. A request that did not fail,
// or that the caller ended, has none. It reads the error the way the request
// log does (its error_source and error_category), so a rule and a webhook
// filter on the same status class agree.
func statusClass(rc *models.RequestContext) string {
	if len(rc.Errors) == 0 {
		return ""
	}
	lastErr := routing.BudgetHopError(rc, rc.Errors[len(rc.Errors)-1])
	if rc.Metadata["call_end"] == "client_cancelled" || errors.Is(lastErr, context.Canceled) {
		return ""
	}
	var apiErr *models.APIError
	if !errors.As(lastErr, &apiErr) {
		return alertpkg.StatusClassServer
	}
	if apiErr.ProviderStatus > 0 || apiErr.ProviderRejected ||
		(apiErr.UpstreamStatus > 0 && !routing.IsModelOrPolicyRefusal(apiErr)) {
		return alertpkg.StatusClassProvider
	}
	if apiErr.Status == 499 {
		return ""
	}
	if apiErr.Status >= 400 && apiErr.Status < 500 {
		return alertpkg.StatusClassClient
	}
	return alertpkg.StatusClassServer
}

// ruleFilter is an org rule's filter for the alerting manager, or nil.
func ruleFilter(f *tenant.AlertRuleFilter) *alertpkg.Filter {
	if f == nil {
		return nil
	}
	return &alertpkg.Filter{
		APIKeys:       f.APIKeys,
		Metadata:      f.Metadata,
		StatusClasses: f.StatusClasses,
	}
}

// getOrgManager returns a lazily-built alerting manager for an org.
func (p *Plugin) getOrgManager(orgID string, alertCfg *tenant.AlertingConfig) *alertpkg.Manager {
	if v, ok := p.orgManagers.Load(orgID); ok {
		return v.(*alertpkg.Manager)
	}

	// Build channels from org config. Webhook, Slack and Teams channels
	// send through the guarded egress client, so an org-set URL cannot reach
	// the operator's internal network.
	client := p.dialer.CallbackClient(alertpkg.ChannelTimeout)
	channels := make(map[string]alertpkg.Channel, len(alertCfg.Channels))
	for _, ch := range alertCfg.Channels {
		if ch == nil {
			continue
		}
		secret := ch.SigningSecret
		if ch.Type == "pagerduty" {
			secret = ch.RoutingKey
		}
		built, ok := alertpkg.NewOrgChannel(client, ch.Type, ch.URL, ch.Headers, secret)
		if !ok {
			slog.Warn("unknown org alert channel type", "org_id", orgID, "name", ch.Name, "type", ch.Type)
			continue
		}
		channels[ch.Name] = built
	}

	// Build rules from org config. Each rule carries its severity
	// (default warning) and its cooldown (default 15m, tenant.
	// DefaultAlertCooldown), and shares its cooldown state and its counts with
	// the rule of the same name in the org's previous manager.
	rules := make([]*alertpkg.Rule, 0, len(alertCfg.Rules))
	keys := make([]string, 0, len(alertCfg.Rules))
	for _, rc := range alertCfg.Rules {
		if rc == nil {
			continue
		}
		keys = append(keys, rc.Name)
	}
	states := p.ruleStates(orgID, keys)
	i := 0
	for _, rc := range alertCfg.Rules {
		if rc == nil {
			continue
		}
		state := states[i]
		i++
		window, ok := ruleWindow(rc.Window)
		if !ok {
			slog.Warn("org alert rule window cannot be used; the rule does not run",
				"org_id", orgID, "rule", rc.Name, "window", rc.Window, "minimum", alertpkg.MinWindow.String())
			continue
		}
		severity, known := rc.AlertSeverity()
		if !known {
			slog.Warn("org alert rule severity not recognised; sent as the default",
				"org_id", orgID, "rule", rc.Name, "severity", rc.Severity, "default", tenant.DefaultAlertSeverity)
		}
		if d, err := time.ParseDuration(rc.Cooldown); rc.Cooldown != "" && (err != nil || d < 0) {
			slog.Warn("org alert rule cooldown is not a duration; using the default",
				"org_id", orgID, "rule", rc.Name, "cooldown", rc.Cooldown, "default", tenant.DefaultAlertCooldown.String())
		}
		cooldown := rc.AlertCooldown()
		rules = append(rules, p.keepCounts(orgID, state, alertpkg.NewRule(
			rc.Name, rc.Metric, rc.Condition, rc.Threshold,
			window, cooldown, rc.Channels,
		).WithSeverity(severity).WithCooldownState(state.cooldown).WithFilter(ruleFilter(rc.Filters))))
	}

	mgr := alertpkg.NewManagerWithChannels(rules, channels, orgID)
	actual, _ := p.orgManagers.LoadOrStore(orgID, mgr)
	return actual.(*alertpkg.Manager)
}

// statesOf is what org's rules hand on.
func (p *Plugin) statesOf(orgID string) *orgRules {
	v, _ := p.orgRules.LoadOrStore(orgID, &orgRules{byRule: map[string]*ruleState{}})
	return v.(*orgRules)
}

// ruleStates returns one state per rule key, in order: the one the org's
// previous manager used for the same key (rule name and its occurrence among
// rules of that name), else a new one. States of rules no longer configured are
// dropped.
func (p *Plugin) ruleStates(orgID string, names []string) []*ruleState {
	org := p.statesOf(orgID)
	org.mu.Lock()
	defer org.mu.Unlock()
	seen := make(map[string]int, len(names))
	next := make(map[string]*ruleState, len(names))
	out := make([]*ruleState, len(names))
	for i, name := range names {
		key := name + "\x00" + strconv.Itoa(seen[name])
		seen[name]++
		st := org.byRule[key]
		if st == nil {
			st = &ruleState{cooldown: alertpkg.NewCooldownState()}
		}
		next[key] = st
		out[i] = st
	}
	org.byRule = next
	return out
}

// keepCounts gives rule the counts of the rule it replaces, and keeps it for
// the one that will replace it.
func (p *Plugin) keepCounts(orgID string, st *ruleState, rule *alertpkg.Rule) *alertpkg.Rule {
	org := p.statesOf(orgID)
	org.mu.Lock()
	defer org.mu.Unlock()
	st.rule = rule.KeepCounts(st.rule)
	if p.shared != nil {
		rule.ShareCounts()
	}
	return rule
}

// dropCounts forgets the counts of an org whose alerting is off: the request
// that is ending now is not in them. Cooldowns stay.
func (p *Plugin) dropCounts(orgID string) {
	v, ok := p.orgRules.Load(orgID)
	if !ok {
		return
	}
	org := v.(*orgRules)
	org.mu.Lock()
	defer org.mu.Unlock()
	for _, st := range org.byRule {
		st.rule = nil
	}
}

// ruleWindow is the window an org rule counts over: one minute when it sets
// none. ok is false when the rule sets a window that is not a duration or is
// shorter than alertpkg.MinWindow.
func ruleWindow(s string) (window time.Duration, ok bool) {
	if s == "" {
		return time.Minute, true
	}
	d, err := time.ParseDuration(s)
	return d, err == nil && d >= alertpkg.MinWindow
}
