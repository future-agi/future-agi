package main

// A log that the control plane has can still wait here, when its answer never came.
// While the control plane does not say so, a restarted gateway counts it twice. That
// ends when it does, and nothing else is taken from a budget then.

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const recountOrg, neighbour = "org-recount", "org-neighbour"

// loggedCalls is a control plane that has the logs of some calls and answers for
// their spend as the real one does: under the names and at the cost that the logs
// have. It takes no log more than once.
type loggedCalls struct {
	*httptest.Server
	mu     sync.Mutex
	logs   map[string]logspool.SpendLine
	status int    // of the log webhook, 0 when it takes them
	refuse string // an org whose logs it does not take
	// malformed is a request whose log it calls malformed.
	malformed string
	reads     int
	// before and after are called once, before and after the next answer for the
	// spend, that of during when it is set.
	before, after func()
	during        string
}

func newLoggedCalls(t *testing.T, calls ...paidCall) *loggedCalls {
	t.Helper()
	p := &loggedCalls{logs: map[string]logspool.SpendLine{}}
	for _, c := range calls {
		p.take([]json.RawMessage{c.entry()})
	}
	p.Server = httptest.NewServer(p)
	t.Cleanup(p.Close)
	return p
}

func (p *loggedCalls) take(entries []json.RawMessage) {
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, entry := range entries {
		if l, err := logspool.SpendOf(entry); err == nil {
			p.logs[l.Org+"/"+l.RequestID] = l
		}
	}
}

func (p *loggedCalls) set(change func()) {
	p.mu.Lock()
	defer p.mu.Unlock()
	change()
}

func (p *loggedCalls) has(id string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	_, ok := p.logs[recountOrg+"/"+id]
	return ok
}

func (p *loggedCalls) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !strings.Contains(r.URL.Path, "spend-summary") {
		var batch struct{ Logs []json.RawMessage }
		_ = json.NewDecoder(r.Body).Decode(&batch)
		status, code := 0, ""
		p.set(func() {
			status = p.status
			for _, entry := range batch.Logs {
				l, _ := logspool.SpendOf(entry)
				if p.refuse != "" && l.Org == p.refuse {
					status = http.StatusUnauthorized
				}
				if status == 0 && p.malformed != "" && l.RequestID == p.malformed {
					status, code = http.StatusBadRequest, "invalid_log_batch"
				}
			}
		})
		if status != 0 {
			w.WriteHeader(status)
			_ = json.NewEncoder(w).Encode(map[string]string{"code": code})
			return
		}
		p.take(batch.Logs)
		return
	}
	period, only := r.URL.Query().Get("period"), r.URL.Query().Get("org_id")
	var before, after func()
	p.set(func() {
		if p.during == "" || p.during == period {
			before, after = p.before, p.after
			p.before, p.after = nil, nil
		}
		p.reads++
	})
	if before != nil {
		before()
	}
	summary := &tenant.SpendSummary{Period: period, PeriodStart: logspool.PeriodStart(period, time.Now()).Format(time.RFC3339), Orgs: map[string]tenant.OrgSpendSummary{}}
	p.set(func() {
		for _, l := range p.logs {
			if only != "" && l.Org != only || !l.In(period, logspool.PeriodStart(period, time.Now())) {
				continue
			}
			o, ok := summary.Orgs[l.Org]
			if !ok {
				o = tenant.OrgSpendSummary{PerKey: map[string]float64{}, PerUser: map[string]float64{}, PerModel: map[string]float64{}}
			}
			o.TotalSpend += l.Cost
			o.PerKey[l.KeyID] += l.Cost
			o.PerUser[l.UserID] += l.Cost
			o.PerModel[l.Model] += l.Cost
			summary.Orgs[l.Org] = o
		}
	})
	_ = json.NewEncoder(w).Encode(map[string]any{"status": true, "result": summary})
	if after != nil {
		after()
	}
}

// paidCall is a call that costs 1, unless it says otherwise. Its log can have
// another cost or model than the budgets count.
type paidCall struct {
	id, org, key, owner, user, model string
	routed                           string // the model that a routing rule sent it to
	cost                             float64
	unpriced                         bool // the budgets count an estimate, and the log has no cost
}

func (c paidCall) record() logging.TraceRecord {
	metadata := map[string]string{"key_org_id": cmp.Or(c.org, recountOrg), "auth_key_name": c.key}
	if !c.unpriced {
		metadata["cost"] = fmt.Sprint(cmp.Or(c.cost, 1))
	}
	return logging.TraceRecord{RequestID: c.id, Timestamp: time.Now(), Model: cmp.Or(c.model, "m-1"), UserID: c.user, Metadata: metadata}
}

func (c paidCall) entry() json.RawMessage {
	cost := cmp.Or(c.cost, 1)
	if c.unpriced {
		cost = 0
	}
	entry, _ := json.Marshal(map[string]any{"request_id": c.id, "timestamp": time.Now().UTC(), "cost": cost, "model": cmp.Or(c.model, "m-1"), "user_id": c.user,
		"metadata": map[string]string{"key_org_id": cmp.Or(c.org, recountOrg), "auth_key_name": c.key}})
	return entry
}

// calls are n calls like c.
func calls(n int, name string, c paidCall) (all []paidCall) {
	for i := range n {
		c.id = fmt.Sprint(name, "-", i)
		all = append(all, c)
	}
	return all
}

// recountGateway is a gateway whose logs wait in a folder.
type recountGateway struct {
	t       *testing.T
	plane   *loggedCalls
	spool   logspool.Spool
	key     []byte
	tenants *tenant.Store
	seeder  *spendSeeder
	orgs    *orgReseeder
	flusher *logging.LogFlusher
}

func newRecountGateway(t *testing.T, plane *loggedCalls, node config.BudgetsConfig, orgs map[string]*tenant.BudgetsConfig) *recountGateway {
	t.Helper()
	return newRecountGatewayWith(t, plane, node, orgs, nil, nil)
}

func newRecountGatewayWith(t *testing.T, plane *loggedCalls, node config.BudgetsConfig, orgs map[string]*tenant.BudgetsConfig,
	redis *redisstate.BudgetStore, wrap func(logspool.Spool) logspool.Spool) *recountGateway {
	t.Helper()
	cfg := spoolConfig(plane.URL)
	node.DefaultPeriod = cmp.Or(node.DefaultPeriod, "monthly")
	cfg.Budgets = node
	g := &recountGateway{t: t, plane: plane, tenants: tenant.NewStore()}
	g.spool, _, _, g.key = newLogSpool(cfg, nil, "", openRoot(t, t.TempDir()))
	if wrap != nil {
		g.spool = wrap(g.spool)
	}
	for org, b := range orgs {
		g.push(org, b)
	}
	plugin, tracker := buildBudgetPlugin(cfg, g.tenants, redis)
	ctx, cancel := context.WithCancel(context.Background())
	g.seeder = newSpendSeeder(cfg, g.tenants, plugin, tracker, redis, g.spool, g.key).stopOn(ctx)
	t.Cleanup(func() { cancel(); g.seeder.background.Wait() })
	g.seeder.waiting.pauses.turn = 300 * time.Millisecond
	g.seeder.recountFirst, g.seeder.recountEvery = 50*time.Millisecond, 300*time.Millisecond
	g.flusher = logging.NewLogFlusher(logging.FormatLogsWebhookURL(plane.URL), "", time.Hour, 100)
	g.flusher.SetSpool(g.spool, g.key)
	g.seeder.waiting.sendWith(g.flusher)
	g.orgs = newOrgReseeder(ctx, plane.URL, "", plugin)
	g.orgs.waiting, g.orgs.seededInDoubt = g.seeder.waiting, g.seeder.seededInDoubt
	return g
}

func (g *recountGateway) push(org string, budgets *tenant.BudgetsConfig) {
	g.t.Helper()
	if err := g.tenants.Set(org, &tenant.OrgConfig{Budgets: budgets}); err != nil {
		g.t.Fatal(err)
	}
}

// changed gives an org new settings, and waits until its spend is read for them.
func (g *recountGateway) changed(org string, budgets *tenant.BudgetsConfig) {
	g.t.Helper()
	g.push(org, budgets)
	g.orgs.orgChanged(org)
	waitFor(g.t, "the org's spend", 20*time.Second, func() bool {
		g.orgs.mu.Lock()
		defer g.orgs.mu.Unlock()
		return len(g.orgs.running) == 0
	})
}

// wait puts the logs of calls into the folder. With inDoubt the control plane may
// have them.
func (g *recountGateway) wait(inDoubt bool, calls ...paidCall) {
	g.t.Helper()
	var entries []json.RawMessage
	for _, c := range calls {
		entries = append(entries, c.entry())
	}
	batch, _, err := logspool.NewBatch(g.key, time.Now(), entries, nil)
	if err == nil {
		batch.Unsure = inDoubt
		_, err = g.spool.Put(context.Background(), batch)
	}
	if err != nil {
		g.t.Fatal(err)
	}
}

// call makes a call, and reports whether the budgets let it through.
func (g *recountGateway) call(c paidCall) bool {
	rc := &models.RequestContext{RequestID: c.id, Model: cmp.Or(c.model, "m-1"), RoutedModel: c.routed, Provider: "openai", UserID: c.user,
		Metadata: map[string]string{tenant.MetadataKeyOrgID: cmp.Or(c.org, recountOrg), "auth_key_name": c.key, "auth_key_owner": c.owner}}
	if g.seeder.budgetPlugin.ProcessRequest(context.Background(), rc).Error != nil {
		return false
	}
	rc.Metadata["cost"] = fmt.Sprint(cmp.Or(c.cost, 1))
	g.seeder.budgetPlugin.ProcessResponse(context.Background(), rc)
	g.flusher.Enqueue(c.record())
	return true
}

// left is how many more calls like c are let through.
func (g *recountGateway) left(c paidCall) (n int) {
	for ; n < 500; n++ {
		c.id = fmt.Sprint("left-", time.Now().UnixNano())
		if !g.call(c) {
			break
		}
	}
	return n
}

// settled waits until the budgets are corrected.
func (g *recountGateway) settled() {
	g.t.Helper()
	settled(g.t, g.seeder)
}

func settled(t *testing.T, s *spendSeeder) {
	t.Helper()
	waitFor(t, "the budgets to be corrected", 20*time.Second, func() bool {
		s.mu.Lock()
		defer s.mu.Unlock()
		return !s.recounting && len(s.waiting.doubts.open()) == 0
	})
}

func (g *recountGateway) wantLeft(when string, c paidCall, want int) {
	g.t.Helper()
	if got := g.left(c); got != want {
		g.t.Errorf("%s, %d more calls are let through, want %d", when, got, want)
	}
}

func userBudget(user string, limit float64) *tenant.BudgetsConfig {
	return &tenant.BudgetsConfig{Enabled: true, Users: map[string]*tenant.BudgetLevelConfig{user: {Limit: limit}}}
}

func nodeBudget(org config.BudgetLevelConfig) config.BudgetsConfig {
	return config.BudgetsConfig{Enabled: true, Org: &org}
}

func TestALogThatTheControlPlaneHadStopsCountingTwice(t *testing.T) {
	arrived := calls(4, "arrived", paidCall{})
	for level, tt := range map[string]struct {
		budgets *tenant.BudgetsConfig
		node    config.BudgetsConfig
	}{
		"the org's":              {budgets: blocking(30, "monthly")},
		"the org's, daily":       {budgets: blocking(30, "daily")},
		"a key's":                {budgets: &tenant.BudgetsConfig{Enabled: true, Keys: map[string]*tenant.BudgetLevelConfig{"key-1": {Limit: 30}}}},
		"a user's":               {budgets: userBudget("user-1", 30)},
		"the node's":             {node: nodeBudget(config.BudgetLevelConfig{Limit: 30})},
		"the node's for a model": {node: nodeBudget(config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"m-1": 30}})},
		"the node's for a key":   {node: config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{"key-1": {Limit: 30}}}},
	} {
		t.Run(level, func(t *testing.T) {
			named := func(calls []paidCall) []paidCall {
				calls = slices.Clone(calls)
				for i := range calls {
					calls[i].key, calls[i].user = "key-1", "user-1"
				}
				return calls
			}
			one := named([]paidCall{{}})[0]
			plane := newLoggedCalls(t, named(slices.Concat(calls(6, "earlier", paidCall{}), arrived))...)
			plane.status = http.StatusUnauthorized
			g := newRecountGateway(t, plane, tt.node, map[string]*tenant.BudgetsConfig{recountOrg: tt.budgets})
			// The control plane had 4 of these 5.
			g.wait(true, named(append(calls(1, "new", paidCall{}), arrived...))...)
			g.seeder.run()

			call := func(id string) {
				c := one
				c.id = id
				if !g.call(c) {
					t.Errorf("the call %q was refused", id)
				}
			}
			// A call before the second read, whose log is still in the buffer, and two
			// that end during it. The buffer is sent after the first of these.
			call("before")
			plane.set(func() {
				plane.before = func() {
					if !plane.has("before") {
						t.Error("the spend is read before the log of an earlier call was sent")
					}
					call("meanwhile")
					g.flusher.Flush()
				}
				plane.after = func() { call("afterwards") }
				plane.status = 0
			})
			g.settled()
			g.wantLeft("after 11 at the start and 3 since", one, 16)
			g.flusher.Flush()
			if !plane.has("meanwhile") || !plane.has("afterwards") {
				t.Error("a log that waited for the read was not sent after it")
			}
		})
	}
}

// A budget counts some calls that are logged under another name, or at no cost. The
// second read takes nothing of these. The gateway runs, and the read comes from a
// change of the settings.
func TestCallsThatAreLoggedOtherwiseStayCounted(t *testing.T) {
	routed := nodeBudget(config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"m-2": 20}})
	for name, tt := range map[string]struct {
		node    config.BudgetsConfig
		budgets *tenant.BudgetsConfig
		call    paidCall
	}{
		"a key's owner, for other users": {budgets: userBudget("owner", 20), call: paidCall{owner: "owner", user: "somebody"}},
		"a model without a price":        {budgets: blocking(20, "monthly"), call: paidCall{unpriced: true}},
		"a model that was routed to":     {node: routed, call: paidCall{routed: "m-2"}},
	} {
		for whose, inDoubt := range map[string]paidCall{
			"its own log is in doubt": {user: "owner", model: "m-2"},
			"a neighbour's is":        {user: "owner", model: "m-2", org: neighbour},
		} {
			t.Run(name+"/"+whose, func(t *testing.T) {
				plane := newLoggedCalls(t)
				g := newRecountGateway(t, plane, tt.node, map[string]*tenant.BudgetsConfig{recountOrg: tt.budgets, neighbour: blocking(5, "monthly")})
				g.seeder.run()
				for _, c := range calls(12, "earlier", tt.call) {
					if !g.call(c) {
						t.Fatal("refused too early")
					}
				}
				g.flusher.Flush()
				// The control plane takes 3 more, and its answer never comes.
				lost := calls(3, "lost", inDoubt)
				for _, c := range lost {
					g.seeder.budgetPlugin.ProcessResponse(context.Background(), &models.RequestContext{RequestID: c.id, Model: c.model, Provider: "openai", UserID: c.user,
						Metadata: map[string]string{tenant.MetadataKeyOrgID: cmp.Or(c.org, recountOrg), "cost": "1"}})
					plane.take([]json.RawMessage{c.entry()})
				}
				plane.set(func() { plane.status = http.StatusUnauthorized })
				g.wait(true, lost...)
				org := cmp.Or(inDoubt.org, recountOrg)
				changed := tt.budgets
				if org == neighbour || changed == nil {
					changed = blocking(500, "monthly")
				}
				g.changed(org, changed)
				if len(g.seeder.waiting.doubts.open()) == 0 {
					t.Fatal("no log was in doubt")
				}
				plane.set(func() { plane.status = 0 })
				g.settled()
				want := 8
				if org == recountOrg || tt.node.Enabled {
					want = 5 // the 3 count there too
				}
				g.wantLeft("after 12 calls of 20, and 3 whose logs were in doubt", tt.call, want)
			})
		}
	}
}

// None of the logs in doubt had arrived.
func TestLogsInDoubtThatNeverArrivedStayCounted(t *testing.T) {
	plane := newLoggedCalls(t, calls(6, "earlier", paidCall{})...)
	plane.status = http.StatusUnauthorized
	g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(20, "monthly")})
	g.wait(true, calls(4, "lost", paidCall{})...)
	g.seeder.run()
	plane.set(func() { plane.status = 0 })
	g.settled()
	g.wantLeft("after 10 calls of 20", paidCall{}, 10)
}

// The control plane still refuses the log of one org. The others do not wait.
func TestAnOrgWhoseLogsAreRefusedDoesNotHoldUpTheOthers(t *testing.T) {
	mine, theirs := calls(4, "mine", paidCall{}), calls(4, "theirs", paidCall{org: neighbour})
	plane := newLoggedCalls(t, append(slices.Clone(mine), theirs...)...)
	plane.status = http.StatusUnauthorized
	g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(10, "monthly"), neighbour: blocking(10, "monthly")})
	g.wait(true, mine...)
	g.wait(true, theirs...)
	g.seeder.run()
	plane.set(func() { plane.status, plane.refuse = 0, neighbour })
	waitFor(t, "the first org", 20*time.Second, func() bool { return !slices.Contains(g.seeder.waiting.doubts.open()["monthly"], recountOrg) })
	g.wantLeft("after 4 calls of 10", paidCall{}, 6)
	g.wantLeft("with 4 calls that can count twice", paidCall{org: neighbour}, 2)
	plane.set(func() { plane.refuse = "" })
	g.settled()
	g.wantLeft("after 6 calls of 10", paidCall{org: neighbour}, 4)
}

// The second read asks for one org, and another one was seeded with logs in doubt
// meanwhile. The answer does not have that one's spend, and says nothing of it.
func TestASecondReadOfOneOrgLeavesTheOthersAlone(t *testing.T) {
	arrived := calls(4, "arrived", paidCall{})
	plane := newLoggedCalls(t, append(calls(3, "earlier", paidCall{org: neighbour}), arrived...)...)
	plane.status = http.StatusUnauthorized
	g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(10, "monthly"), neighbour: blocking(10, "monthly")})
	g.seeder.recountFirst = time.Hour // the test does it
	g.wait(true, arrived...)
	g.wait(true, calls(2, "lost", paidCall{org: neighbour})...)
	g.seeder.run()
	plane.set(func() { plane.status = 0 })
	g.seeder.waiting.pause(g.seeder.ctx, true, true).resume() // sends the logs
	g.seeder.recountPeriod("monthly", []string{recountOrg})
	if open := g.seeder.waiting.doubts.open()["monthly"]; !slices.Equal(open, []string{neighbour}) {
		t.Errorf("%v are not settled, want %v", open, neighbour)
	}
	g.wantLeft("after 4 calls of 10", paidCall{}, 6)
	g.wantLeft("after 5 calls of 10", paidCall{org: neighbour}, 5)
}

// The read takes longer than the logs of later calls wait for it, so they can be in
// it or not. It is read again then.
func TestASecondReadThatIsSlowIsNotTheLast(t *testing.T) {
	arrived := calls(4, "arrived", paidCall{})
	plane := newLoggedCalls(t, append(calls(6, "earlier", paidCall{}), arrived...)...)
	plane.status = http.StatusUnauthorized
	g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(30, "monthly")})
	g.seeder.recountHold = 50 * time.Millisecond
	g.wait(true, arrived...)
	g.seeder.run()
	plane.set(func() {
		plane.status = 0
		plane.before = func() {
			for _, c := range calls(3, "meanwhile", paidCall{}) {
				g.call(c)
			}
			time.Sleep(200 * time.Millisecond)
			g.flusher.Flush()
			if !plane.has("meanwhile-0") {
				t.Error("the logs of later calls still wait for the read")
			}
		}
	})
	g.settled()
	g.wantLeft("after 13 calls of 30", paidCall{}, 17)
}

// unreadableSpool cannot be read while broken is set.
type unreadableSpool struct {
	logspool.Spool
	broken atomic.Bool
}

func (s *unreadableSpool) Snapshot(ctx context.Context, last *logspool.Raw, keys ...[]byte) (*logspool.Raw, error) {
	if s.broken.Load() {
		return nil, errors.New("unreadable")
	}
	return s.Spool.Snapshot(ctx, last, keys...)
}

func TestASecondReadWithoutTheWaitingLogsChangesNothing(t *testing.T) {
	arrived := calls(4, "arrived", paidCall{})
	plane := newLoggedCalls(t, arrived...)
	plane.status = http.StatusUnauthorized
	var spool *unreadableSpool
	g := newRecountGatewayWith(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(30, "monthly")}, nil,
		func(s logspool.Spool) logspool.Spool { spool = &unreadableSpool{Spool: s}; return spool })
	g.wait(true, arrived...)
	g.wait(false, calls(9, "waiting", paidCall{org: neighbour})...)
	g.wait(false, calls(9, "waiting", paidCall{})...)
	g.seeder.run()
	reads := 0
	plane.set(func() {
		plane.status, plane.refuse, reads = 0, neighbour, plane.reads
		plane.before = func() { spool.broken.Store(true) }
	})
	waitFor(t, "a second read", 20*time.Second, func() bool { plane.mu.Lock(); defer plane.mu.Unlock(); return plane.reads > reads })
	time.Sleep(100 * time.Millisecond)
	g.wantLeft("with 17 calls counted of 30", paidCall{}, 13)
	spool.broken.Store(false)
	g.settled()
	g.wantLeft("with the 4 that counted twice", paidCall{}, 4)
}

// The control plane never takes a log that it calls malformed. Nobody can tell then
// which of that org's logs count twice. Of the other orgs' logs one can.
func TestNothingIsTakenBackOfAnOrgWhoseLogsWereLost(t *testing.T) {
	for org, want := range map[string]int{recountOrg: 30 - 1 - 2*4, neighbour: 30 - 4} {
		t.Run(org, func(t *testing.T) {
			arrived := calls(4, "arrived", paidCall{})
			plane := newLoggedCalls(t, arrived...)
			plane.status, plane.malformed = http.StatusUnauthorized, "malformed"
			g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(30, "monthly"), neighbour: blocking(30, "monthly")})
			g.wait(true, arrived...)
			g.seeder.run()
			g.call(paidCall{id: "malformed", org: org})
			plane.set(func() { plane.status = 0 })
			g.flusher.Flush()
			if g.flusher.Dropped() != 1 {
				t.Fatalf("%d logs are lost, want 1", g.flusher.Dropped())
			}
			g.settled()
			g.wantLeft("after the malformed log", paidCall{}, want)
		})
	}
}

// With Redis no log has a copy on the disk, so a killed gateway loses those that it
// holds in memory. While the recorded spend is read a second time, the logs of new
// calls are sent as soon as ever, and still count once.
func TestTheLogsOfNewCallsAreNotHeldForASlowSecondReadWithRedis(t *testing.T) {
	c, prefix := seedRedis(t)
	arrived := calls(4, "arrived", paidCall{})
	plane := newLoggedCalls(t, append(calls(6, "earlier", paidCall{}), arrived...)...)
	plane.status = http.StatusUnauthorized
	store := redisstate.NewBudgetStore(c, prefix+"budget:")
	g := newRecountGatewayWith(t, plane, config.BudgetsConfig{Enabled: true, Org: &config.BudgetLevelConfig{Limit: 1000}},
		map[string]*tenant.BudgetsConfig{recountOrg: blocking(100, "monthly")}, store,
		func(logspool.Spool) logspool.Spool { return logspool.NewStore(c, prefix, "monthly", 0) })
	g.flusher = logging.NewLogFlusher(logging.FormatLogsWebhookURL(plane.URL), "", 200*time.Millisecond, 100)
	g.flusher.SetSpool(g.spool, g.key)
	g.seeder.waiting.sendWith(g.flusher)
	g.wait(true, arrived...)
	g.seeder.run()
	var slow atomic.Bool
	plane.set(func() {
		plane.status = 0
		plane.before = func() {
			slow.Store(true)
			g.call(paidCall{id: "meanwhile"})
			for end := time.Now().Add(5 * time.Second); !plane.has("meanwhile"); time.Sleep(5 * time.Millisecond) {
				if time.Now().After(end) {
					t.Error("the log of a new call is only in memory for as long as the read takes")
					return
				}
			}
		}
	})
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	go g.flusher.Run(ctx)
	g.settled()
	if !slow.Load() {
		t.Fatal("there was no second read")
	}
	// The start made the counter in Redis with the logs in doubt, and they stay there.
	if got, _, _ := store.GetSpend(recountOrg, "org", "", "monthly"); got != 11+4 {
		t.Errorf("Redis counts %v in the end, want 15", got)
	}
	if got, _ := g.seeder.tracker.GetSpend("org", ""); got != 11 {
		t.Errorf("the gateway counts %v in the end, want 11", got)
	}
}

// The settings change while a log is in doubt since the start, and again. What other
// gateways spent meanwhile is only in the later reads, and it stays.
func TestEachReadInDoubtIsCorrectedOnItsOwn(t *testing.T) {
	for name, arrives := range map[string]bool{"the logs arrive before the last change": true, "after it": false} {
		t.Run(name, func(t *testing.T) {
			arrived := calls(4, "arrived", paidCall{})
			plane := newLoggedCalls(t, append(calls(6, "earlier", paidCall{}), arrived...)...)
			plane.status = http.StatusUnauthorized
			g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(100, "monthly")})
			g.seeder.recountFirst = time.Second // not before the changes
			g.wait(true, arrived...)
			g.seeder.run()
			g.call(paidCall{id: "own"})
			other := func(n int, name string) {
				for _, c := range calls(n, name, paidCall{}) {
					plane.take([]json.RawMessage{c.entry()})
				}
			}
			other(5, "second gateway")
			g.changed(recountOrg, blocking(101, "monthly"))
			other(3, "third gateway")
			if arrives {
				plane.set(func() { plane.status = 0 })
			}
			g.changed(recountOrg, blocking(102, "monthly"))
			plane.set(func() { plane.status = 0 })
			g.settled()
			g.wantLeft("after 19 calls of 102", paidCall{}, 83)
		})
	}
}

// A budget that is seeded in doubt while the spend is read again is corrected after
// a read of its own.
func TestASeedDuringTheSecondReadIsCorrectedToo(t *testing.T) {
	mine, theirs := calls(4, "mine", paidCall{}), calls(4, "theirs", paidCall{org: neighbour})
	plane := newLoggedCalls(t, append(slices.Clone(mine), theirs...)...)
	plane.status = http.StatusUnauthorized
	g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: blocking(10, "monthly"), neighbour: {}})
	g.wait(true, mine...)
	g.seeder.run()
	plane.set(func() {
		plane.status = 0
		plane.before = func() {
			plane.set(func() { plane.refuse = neighbour })
			g.wait(true, theirs...)
			g.changed(neighbour, blocking(10, "monthly"))
			plane.set(func() { plane.refuse = "" })
		}
	})
	g.settled()
	g.wantLeft("after 4 calls of 10", paidCall{}, 6)
	g.wantLeft("after 4 calls of 10", paidCall{org: neighbour}, 6)
}

// An org's settings can arrive when the budgets were corrected already. Its spend
// was read before that.
func TestALateOrgStopsCountingTwice(t *testing.T) {
	arrived := calls(4, "arrived", paidCall{})
	plane := newLoggedCalls(t, arrived...)
	plane.status = http.StatusUnauthorized
	g := newRecountGateway(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{neighbour: {}})
	g.wait(true, arrived...)
	g.seeder.run()
	plane.set(func() { plane.status = 0 })
	g.settled()

	g.push(recountOrg, blocking(10, "monthly"))
	waitFor(t, "the late org", 20*time.Second, func() bool {
		return g.seeder.budgetPlugin.ProcessRequest(context.Background(), failClosedRequest(recountOrg)).Error == nil
	})
	g.settled()
	time.Sleep(100 * time.Millisecond)
	g.wantLeft("after 4 calls of 10", paidCall{}, 6)
}

// Two gateways on one Redis start one after the other while the control plane takes no
// logs. The budget was set after the calls, so that Redis has no counter for it. What
// one gateway lets through, the other one knows. Logs that had arrived count twice in
// Redis, and stay there: nobody can tell which calls its counter had already.
func TestTwoGatewaysThatStartInAnOutageKeepOneBudget(t *testing.T) {
	const limit, recorded, waiting = 100, 10, 40
	levels := map[string]func(b *tenant.BudgetsConfig, period string){
		"org": func(b *tenant.BudgetsConfig, period string) {
			b.OrgLimit, b.OrgPeriod, b.HardLimit = limit, period, true
		},
		"key": func(b *tenant.BudgetsConfig, period string) {
			b.Keys = map[string]*tenant.BudgetLevelConfig{"k": {Limit: limit, Period: period}}
		},
		"user": func(b *tenant.BudgetsConfig, period string) {
			b.Users = map[string]*tenant.BudgetLevelConfig{"u": {Limit: limit, Period: period}}
		},
	}
	for level, set := range levels {
		for _, period := range []string{"monthly", "daily"} {
			for n := range 4 {
				// The settings can come before the start has read the spend.
				arrived, settingsFirst := n%2 == 1, n >= 2
				t.Run(fmt.Sprintf("%s/%s/arrived %v/settings first %v", level, period, arrived, settingsFirst), func(t *testing.T) {
					c, prefix := seedRedis(t)
					call := paidCall{key: "k", user: "u"}
					inDoubt := calls(waiting, "waiting", call)
					plane := newLoggedCalls(t, calls(recorded, "earlier", call)...)
					if arrived {
						for _, one := range inDoubt {
							plane.take([]json.RawMessage{one.entry()})
						}
					}
					plane.status = http.StatusInternalServerError
					budgets := &tenant.BudgetsConfig{Enabled: true}
					set(budgets, period)
					var gateways []*recountGateway
					for range 2 {
						known := budgets
						if settingsFirst {
							known = &tenant.BudgetsConfig{}
						}
						g := newRecountGatewayWith(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: known},
							redisstate.NewBudgetStore(c, prefix+"budget:"), func(logspool.Spool) logspool.Spool { return logspool.NewStore(c, prefix, "monthly", 0) })
						if len(gateways) == 0 {
							g.wait(true, inDoubt...)
						} else { // one install has one key
							g.key = gateways[0].key
							g.seeder.waiting.key = g.key
							g.flusher.SetSpool(g.spool, g.key)
						}
						if settingsFirst {
							g.seeder.budgetPlugin.RequireSpendSeed()
							g.changed(recountOrg, budgets)
						}
						g.seeder.run()
						waitFor(t, "the start", 20*time.Second, func() bool { return len(g.seeder.budgetPlugin.UnreadSeedPeriods()) == 0 })
						gateways = append(gateways, g)
					}
					settle := func() {
						plane.set(func() { plane.status = 0 })
						for _, g := range gateways {
							g.settled()
						}
					}
					want := limit - recorded - waiting
					if arrived {
						settle()
						want -= waiting
					}
					through := 0
					for i, refused := 0, 0; refused < 2; i++ {
						one := call
						one.id = fmt.Sprint("new-", i)
						if gateways[i%2].call(one) {
							through, refused = through+1, 0
						} else {
							refused++
						}
					}
					if through != want {
						t.Errorf("%d calls are let through, want %d", through, want)
					}
					settle()
					if spend, _, _ := gateways[0].seeder.redisBudgetStore.GetSpend(recountOrg, level, map[string]string{"key": "k", "user": "u"}[level], period); spend != limit {
						t.Errorf("Redis counts %v in the end, want %d", spend, limit)
					}
				})
			}
		}
	}
}

// The gateways are replaced by those of this version during an outage. Logs that an older
// one stored had arrived, which it did not note. The counter in Redis has their calls
// already, and stays as it is.
func TestAnUpdateDuringAnOutageLeavesTheCounterInRedisRight(t *testing.T) {
	const limit, recorded, waiting = 100, 10, 40
	for _, settingsFirst := range []bool{false, true} {
		t.Run(fmt.Sprintf("settings first %v", settingsFirst), func(t *testing.T) {
			c, prefix := seedRedis(t)
			arrived := calls(waiting, "waiting", paidCall{})
			plane := newLoggedCalls(t, append(calls(recorded, "earlier", paidCall{}), arrived...)...)
			plane.status = http.StatusServiceUnavailable
			store := redisstate.NewBudgetStore(c, prefix+"budget:")
			store.RecordSpend(recountOrg, "org", "", "monthly", "m-1", recorded+waiting)
			shared := func(when string, want float64) {
				t.Helper()
				if got, _, _ := store.GetSpend(recountOrg, "org", "", "monthly"); got != want {
					t.Errorf("%s, Redis counts %v, want %v", when, got, want)
				}
			}
			var gateways []*recountGateway
			for range 2 {
				known := blocking(limit, "monthly")
				if settingsFirst {
					known = &tenant.BudgetsConfig{}
				}
				g := newRecountGatewayWith(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: known}, store,
					func(logspool.Spool) logspool.Spool { return logspool.NewStore(c, prefix, "monthly", 0) })
				if len(gateways) == 0 {
					g.wait(false, arrived...)
					c.Redis().Del(context.Background(), prefix+"logspool:v1:k") // an older gateway does not write it
				} else {
					g.key = gateways[0].key
					g.seeder.waiting.key = g.key
					g.flusher.SetSpool(g.spool, g.key)
				}
				if settingsFirst {
					g.seeder.budgetPlugin.RequireSpendSeed()
					g.changed(recountOrg, blocking(limit, "monthly"))
				}
				g.seeder.run()
				shared("after a start", recorded+waiting)
				gateways = append(gateways, g)
			}
			plane.set(func() { plane.status = 0 })
			for _, g := range gateways {
				g.settled()
			}
			through := 0
			for i, refused := 0, 0; refused < 2; i++ {
				if gateways[i%2].call(paidCall{id: fmt.Sprint("new-", i)}) {
					through, refused = through+1, 0
				} else {
					refused++
				}
			}
			if through != limit-recorded-waiting {
				t.Errorf("%d calls are let through, want %d", through, limit-recorded-waiting)
			}
			shared("in the end", limit)
		})
	}
}

// A budget is set while logs are in doubt, and calls go on during the second read, also
// when that takes longer than their logs are held. The counter of an org and that of a
// user have all of them in the end.
func TestTheCountersInRedisHaveTheCallsDuringTheSecondRead(t *testing.T) {
	const inDoubt, later, limit = 6, 8, 100
	for _, level := range []string{"org", "user"} {
		for _, slow := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/slow %v", level, slow), func(t *testing.T) {
				c, prefix := seedRedis(t)
				call, key := paidCall{user: "u"}, ""
				budgets := blocking(limit, "daily")
				if level == "user" {
					budgets, key = &tenant.BudgetsConfig{Enabled: true, Users: map[string]*tenant.BudgetLevelConfig{"u": {Limit: limit, Period: "daily"}}}, "u"
				}
				plane := newLoggedCalls(t)
				plane.status = http.StatusUnauthorized
				store := redisstate.NewBudgetStore(c, prefix+"budget:")
				g := newRecountGatewayWith(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: {}}, store,
					func(logspool.Spool) logspool.Spool { return logspool.NewStore(c, prefix, "monthly", 0) })
				g.flusher = logging.NewLogFlusher(logging.FormatLogsWebhookURL(plane.URL), "", 200*time.Millisecond, 100)
				g.flusher.SetSpool(g.spool, g.key)
				g.seeder.waiting.sendWith(g.flusher)
				g.seeder.recountFirst = 500 * time.Millisecond // after the change of the settings
				g.wait(true, calls(inDoubt, "waiting", call)...)
				g.seeder.run()
				g.seeder.budgetPlugin.MarkSpendSeeded() // the start is over
				g.changed(recountOrg, budgets)
				plane.set(func() {
					plane.status, plane.during = 0, "daily"
					plane.after = func() {
						for _, one := range calls(later, "meanwhile", call) {
							g.call(one)
						}
						if slow {
							time.Sleep(500 * time.Millisecond)
						}
					}
				})
				ctx, stop := context.WithCancel(context.Background())
				defer stop()
				go g.flusher.Run(ctx)
				g.settled()
				if spend, _, _ := store.GetSpend(recountOrg, level, key, "daily"); spend != inDoubt+later {
					t.Errorf("Redis counts %v, want %d", spend, inDoubt+later)
				}
				g.wantLeft("after 14 calls of 100", call, limit-inDoubt-later)
			})
		}
	}
}

// The gateway's own budgets are counted in Redis too when video is on.
func TestTheGatewaysOwnBudgetInRedisHasLogsInDoubt(t *testing.T) {
	c, prefix := seedRedis(t)
	store := redisstate.NewBudgetStore(c, prefix+"budget:")
	cfg := config.DefaultConfig()
	cfg.Video.Enabled = true
	cfg.Budgets = config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: &config.BudgetLevelConfig{Limit: 100},
		Keys: map[string]config.BudgetLevelConfig{"k": {Limit: 100}}}
	summary := func(spend float64) *tenant.SpendSummary {
		return &tenant.SpendSummary{Period: "monthly", PeriodStart: logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{recountOrg: {TotalSpend: spend, PerKey: map[string]float64{"k": spend}}}}
	}
	inDoubt := summary(50)
	inDoubt.Sure, inDoubt.Doubt = summary(10), 7
	want := func(when string, want float64) {
		t.Helper()
		for level, key := range map[string]string{"global_org": "", "global_key": "k"} {
			if got, _, _ := store.GetSpend("", level, key, "monthly"); got != want {
				t.Errorf("%s, Redis counts %v for %s, want %v", when, got, level, want)
			}
		}
	}
	_, tracker := buildBudgetPlugin(cfg, tenant.NewStore(), store)
	seedNodeTracker(tracker, "monthly", inDoubt)
	want("at first", 50)
	tracker.LowerDoubt(7, func(string, string) budgetpkg.Spend { return budgetpkg.Spend{Total: 30} }, true)
	want("once 30 counted twice", 50) // other gateways count there
}

// Another gateway drops the waiting logs, here because it has another key. They are
// never recorded then, and must not look as if they counted twice.
func TestNothingIsTakenBackWhenAnotherGatewayDropsLogs(t *testing.T) {
	c, prefix := seedRedis(t)
	plane := newLoggedCalls(t, calls(10, "earlier", paidCall{})...)
	plane.status = http.StatusInternalServerError
	gateway := func() *recountGateway {
		return newRecountGatewayWith(t, plane, config.BudgetsConfig{}, map[string]*tenant.BudgetsConfig{recountOrg: {}},
			redisstate.NewBudgetStore(c, prefix+"budget:"), func(logspool.Spool) logspool.Spool { return logspool.NewStore(c, prefix, "monthly", 0) })
	}
	g, other := gateway(), gateway()
	g.wait(true, calls(40, "waiting", paidCall{})...)
	g.seeder.run()
	g.seeder.budgetPlugin.MarkSpendSeeded() // the start is over
	g.changed(recountOrg, blocking(100, "daily"))
	lease, err := other.spool.Acquire(context.Background())
	for ; lease == nil && err == nil; lease, err = other.spool.Acquire(context.Background()) {
		time.Sleep(10 * time.Millisecond)
	}
	if err != nil {
		t.Fatal(err)
	}
	other.flusher.SendUnsure(context.Background(), lease)
	lease.Release(context.Background())
	if waiting, err := g.spool.Waiting(context.Background()); err != nil || len(waiting) > 0 {
		t.Fatalf("%v still wait (%v)", waiting, err)
	}
	plane.set(func() { plane.status = 0 })
	g.settled()
	g.wantLeft("after 50 calls of 100", paidCall{}, 50)
}

// A counter in Redis that is there already is left alone for logs in doubt, at a start,
// after a change of the settings, and when they are settled: it can have counted these
// calls itself. One that a start makes has them, and keeps them.
func TestLogsInDoubtLeaveACounterInRedisAlone(t *testing.T) {
	c, prefix := seedRedis(t)
	for name, counted := range map[string]float64{"its counter is right": 11, "it has no counter": 0} {
		t.Run(name, func(t *testing.T) {
			arrived := calls(4, "arrived", paidCall{})
			plane := newLoggedCalls(t, append(calls(6, "earlier", paidCall{}), arrived...)...)
			plane.status = http.StatusUnauthorized
			store := redisstate.NewBudgetStore(c, prefix+strings.ReplaceAll(name, " ", "")+":")
			want := 11 + 4.0 // those that arrived are in the read, too
			if counted > 0 {
				store.RecordSpend(recountOrg, "org", "", "monthly", "m-1", counted)
				want = counted
			}
			start := func() *recountGateway {
				g := newRecountGatewayWith(t, plane, config.BudgetsConfig{Enabled: true, Org: &config.BudgetLevelConfig{Limit: 1000}},
					map[string]*tenant.BudgetsConfig{recountOrg: blocking(100, "monthly")}, store, nil)
				return g
			}
			shared := func(when string, want float64) {
				t.Helper()
				if got, _, _ := store.GetSpend(recountOrg, "org", "", "monthly"); got != want {
					t.Errorf("%s, Redis counts %v, want %v", when, got, want)
				}
			}
			g := start()
			g.wait(true, append(calls(1, "new", paidCall{}), arrived...)...)
			g.seeder.run()
			shared("after the start", want)
			g.changed(recountOrg, blocking(101, "monthly"))
			shared("after a change of the settings", want)
			plane.set(func() {
				plane.status = 0
				// Its log is not in the read.
				plane.before = func() { g.call(paidCall{id: "meanwhile"}) }
			})
			g.settled()
			shared("after the second read", want+1)
			if got, _ := g.seeder.tracker.GetSpend("org", ""); got != 12 {
				t.Errorf("the gateway counts %v in the end, want 12", got)
			}
			next := start() // no log is in doubt any more
			next.seeder.run()
			shared("after the next start", want+1)
			next.wantLeft("after the next start", paidCall{}, 100-int(want+1))
		})
	}
}

// Its counters began anew when the day ended, so that nothing is left to take back.
func TestADoubtEndsWithItsPeriod(t *testing.T) {
	var d doubts
	start := logspool.PeriodStart("daily", time.Now())
	spend := func(total float64) *tenant.SpendSummary {
		return &tenant.SpendSummary{Period: "daily", PeriodStart: start.Format(time.RFC3339), Orgs: map[string]tenant.OrgSpendSummary{recountOrg: {TotalSpend: total}}}
	}
	id := d.begin(spendQuery{period: "daily"}, start.AddDate(0, 0, -1), spend(4), spend(8),
		&logspool.Spend{Orgs: map[string]*tenant.OrgSpendSummary{recountOrg: {TotalSpend: 4}}}, lostLogs{})
	d.cut("daily")
	d.settle("daily", spend(0), func(string) bool { return false }, lostLogs{}, true)
	if twice, open := d.known(id, true); len(twice) > 0 || len(open) > 0 {
		t.Errorf("%v count twice and %v is open, a day later", twice, open)
	}
	if d.Watching() {
		t.Error("the logs that come in are still counted")
	}
}

// The logs of new calls were not held until the read ended, and nobody knows whether
// it has them. It settles the org all the same when all that can count twice shows.
func TestALogAfterTheCutLeavesAnOrgOpenOnlyWhenItCanHideSomething(t *testing.T) {
	summary := func(total float64) *tenant.SpendSummary {
		return &tenant.SpendSummary{Period: "monthly", PeriodStart: logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{recountOrg: {TotalSpend: total}}}
	}
	for name, tc := range map[string]struct {
		now, twice   float64
		shared, open bool
	}{
		"the read does not have it": {now: 10, twice: 4},
		"nor the counter in Redis":  {now: 10, twice: 4, shared: true, open: true},
		"it does":                   {now: 11, twice: 3, open: true},
	} {
		t.Run(name, func(t *testing.T) {
			d := doubts{shared: tc.shared}
			id := d.begin(spendQuery{period: "monthly"}, logspool.PeriodStart("monthly", time.Now()), summary(10), summary(14),
				&logspool.Spend{Orgs: map[string]*tenant.OrgSpendSummary{recountOrg: {TotalSpend: 4}}}, lostLogs{})
			d.cut("monthly")
			d.Logged(logspool.SpendLine{Org: recountOrg, RequestID: "later", Cost: 1, StartedAt: time.Now()})
			d.settle("monthly", summary(tc.now), func(string) bool { return false }, lostLogs{}, false)
			twice, open := d.known(id, true)
			if got := twice[recountOrg].at("org", "").Total; got != tc.twice || open[recountOrg] != tc.open {
				t.Errorf("%v counts twice and the org is open: %v; want %v and %v", got, open[recountOrg], tc.twice, tc.open)
			}
		})
	}
}

// The settings of an org change while the second read of an earlier seed runs. That
// read says nothing of the new seed, which waits for the next one.
func TestASeedNewerThanTheSecondReadIsNotSettledByIt(t *testing.T) {
	summary := func(total float64) *tenant.SpendSummary {
		return &tenant.SpendSummary{Period: "monthly", PeriodStart: logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{recountOrg: {TotalSpend: total}}}
	}
	var d doubts
	begin := func(recorded, doubt float64) uint64 {
		return d.begin(spendQuery{org: recountOrg, period: "monthly"}, logspool.PeriodStart("monthly", time.Now()), summary(recorded), summary(recorded+doubt),
			&logspool.Spend{Orgs: map[string]*tenant.OrgSpendSummary{recountOrg: {TotalSpend: doubt}}}, lostLogs{})
	}
	never := func(string) bool { return false }
	begin(10, 3)
	d.cut("monthly")
	newer := begin(12, 3) // two were recorded meanwhile, and the 3 are really missing
	d.settle("monthly", summary(10), never, lostLogs{}, true)
	if twice, open := d.known(newer, true); len(twice) > 0 || !open[recountOrg] {
		t.Errorf("%v counts twice of the newer seed, and %v is open", twice, open)
	}
	d.cut("monthly")
	d.settle("monthly", summary(15), never, lostLogs{}, true)
	if twice, open := d.known(newer, true); twice[recountOrg].at("org", "").Total != 0 || len(open) > 0 {
		t.Errorf("%v counts twice of the newer seed after its own read, and %v is open", twice, open)
	}
}

// Recorded spend can go down for other reasons, as when old logs are deleted. What is
// taken from a budget is bounded by the logs that can count twice there.
func TestWhatIsTakenFromABudgetIsBounded(t *testing.T) {
	spend := func(total float64, keys map[string]float64) tenant.OrgSpendSummary {
		return tenant.OrgSpendSummary{TotalSpend: total, PerKey: keys}
	}
	for name, tc := range map[string]struct {
		recorded, doubt, now tenant.OrgSpendSummary
		org, key             float64 // what is taken
	}{
		"all were recorded": {recorded: spend(10, map[string]float64{"k": 6}), doubt: spend(3, map[string]float64{"k": 3}),
			now: spend(10, map[string]float64{"k": 6}), org: 3, key: 3},
		"by the logs in doubt": {recorded: spend(10, map[string]float64{"k": 6}), doubt: spend(3, map[string]float64{"k": 1}),
			now: spend(4, map[string]float64{"k": 2}), org: 3, key: 1},
		"by what had been recorded": {recorded: spend(2, map[string]float64{"k": 1}), doubt: spend(9, map[string]float64{"k": 9}),
			now: spend(1, nil), org: 2, key: 1},
		"by what counts twice for the org": {recorded: spend(10, map[string]float64{"k": 6}), doubt: spend(5, map[string]float64{"k": 5}),
			now: spend(13, map[string]float64{"k": 6}), org: 2, key: 2},
		"never below nothing": {recorded: spend(10, map[string]float64{"k": 6}), doubt: spend(3, map[string]float64{"k": 3}),
			now: spend(20, map[string]float64{"k": 16})},
	} {
		t.Run(name, func(t *testing.T) {
			summary := func(o tenant.OrgSpendSummary) *tenant.SpendSummary {
				return &tenant.SpendSummary{Period: "monthly", PeriodStart: logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339),
					Orgs: map[string]tenant.OrgSpendSummary{recountOrg: o}}
			}
			merged := spend(tc.recorded.TotalSpend+tc.doubt.TotalSpend, map[string]float64{"k": tc.recorded.PerKey["k"] + tc.doubt.PerKey["k"]})
			var d doubts
			id := d.begin(spendQuery{period: "monthly"}, logspool.PeriodStart("monthly", time.Now()), summary(tc.recorded), summary(merged),
				&logspool.Spend{Orgs: map[string]*tenant.OrgSpendSummary{recountOrg: &tc.doubt}}, lostLogs{})
			d.cut("monthly")
			d.settle("monthly", summary(tc.now), func(string) bool { return false }, lostLogs{}, true)
			twice, _ := d.known(id, true)
			if org, key := twice[recountOrg].at("org", "").Total, twice[recountOrg].at("key", "k").Total; org != tc.org || key != tc.key {
				t.Errorf("%v is taken from the org and %v from its key, want %v and %v", org, key, tc.org, tc.key)
			}
		})
	}
}

// Two orgs change their settings one after the other while waiting logs are
// delivered. The second one's first read got no pause, and a log was delivered
// while its spend was read.
func TestTwoOrgsThatChangeDuringTheDeliveriesCountEachLogOnce(t *testing.T) {
	const many = 300
	c, prefix := seedRedis(t)
	logs := logspool.NewStore(c, prefix, "monthly", 0)
	plane := newPeriodPlane(t)
	plane.spent[waitingOrg] = 20
	plane.takes = 10 * time.Millisecond
	g := bootGateway(t, plane, gatewayRedis{counters: redisstate.NewBudgetStore(c, prefix+"budget:"), logs: logs},
		config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{waitingOrg: {}, "first": {}})
	g.seeder.run()
	g.waitForTheEnd()
	manyWaitingLogs(t, logs, waitingOrg, many)
	deliverWaitingLogs(t, logs, plane)
	left := func() int {
		waiting, err := logs.Waiting(context.Background())
		if err != nil {
			return many
		}
		return len(waiting)
	}
	waitFor(t, "the first delivery", 10*time.Second, func() bool { return left() < many })
	g.push("first", blocking(1000, "daily"))
	g.orgs.orgChanged("first")
	time.Sleep(4 * time.Second)
	g.push(waitingOrg, blocking(1000, "daily"))
	g.orgs.orgChanged(waitingOrg)
	waitFor(t, "all deliveries", 60*time.Second, func() bool { return left() == 0 })
	counted := func() float64 {
		spend, _, _ := g.seeder.redisBudgetStore.GetSpend(waitingOrg, "org", "", "daily")
		return spend
	}
	waitFor(t, "the org's spend", 20*time.Second, func() bool { return counted() >= many+20 })
	time.Sleep(time.Second)
	if got := counted(); got != many+20 {
		t.Errorf("counted %v, %d are spent", got, many+20)
	}
}
