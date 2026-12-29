package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// historyLog is the log of one call that cost 1.
type historyLog struct {
	// recorded: the control plane has it. waiting: it waits in Redis, and unsure: the
	// control plane may have it.
	recorded, waiting, unsure bool

	memory int  // the gateway that has it in memory, -1 for none
	held   bool // for the second read
}

// history is three gateways on one Redis, of which each step is taken at random.
type history struct {
	t        *testing.T
	r        *rand.Rand
	store    *redisstate.BudgetStore
	tenants  *tenant.Store
	period   string
	active   bool // the budget is there
	gateways [3]*spendSeeder
	logs     []*historyLog
	steps    []string
	// floor is the counter as a gateway without these corrections keeps it: a start
	// raises it to all logs, and nothing lowers it. there is set when it is.
	floor float64
	there bool
}

func (h *history) did(format string, args ...any) {
	h.steps = append(h.steps, fmt.Sprintf(format, args...))
}

func (h *history) count(want func(*historyLog) bool) (n float64) {
	for _, l := range h.logs {
		if want(l) {
			n++
		}
	}
	return n
}

func (h *history) summary(spend float64) *tenant.SpendSummary {
	return &tenant.SpendSummary{Period: h.period, PeriodStart: logspool.PeriodStart(h.period, time.Now()).Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{recountOrg: {TotalSpend: spend, PerModel: map[string]float64{"m": spend}}}}
}

// read is the recorded spend with the logs that wait, as waitingLogs.addTo returns it.
func (h *history) read(s *spendSeeder) *tenant.SpendSummary {
	recorded := h.count(func(l *historyLog) bool { return l.recorded })
	sure := recorded + h.count(func(l *historyLog) bool { return l.waiting && !l.unsure })
	doubt := h.count(func(l *historyLog) bool { return l.waiting && l.unsure })
	summary := h.summary(sure + doubt)
	if doubt > 0 {
		inDoubt := h.summary(doubt).Orgs[recountOrg]
		summary.Sure = h.summary(sure)
		summary.Doubt = s.waiting.doubts.begin(spendQuery{period: h.period}, logspool.PeriodStart(h.period, time.Now()), h.summary(recorded), summary,
			&logspool.Spend{Orgs: map[string]*tenant.OrgSpendSummary{recountOrg: &inDoubt}}, lostLogs{})
	}
	return summary
}

func (h *history) start(g int) {
	cfg := spoolConfig("http://127.0.0.1:1")
	cfg.Budgets.DefaultPeriod = "monthly"
	plugin, _ := buildBudgetPlugin(cfg, h.tenants, h.store)
	s := &spendSeeder{cfg: cfg, tenantStore: h.tenants, budgetPlugin: plugin, redisBudgetStore: h.store, waiting: &waitingLogs{}, recounting: true}
	s.waiting.doubts.shared = true
	h.gateways[g] = s
	h.did("start%d", g)
	if !h.active {
		return // seedSummary leaves out an org without budgets
	}
	all := h.count(func(l *historyLog) bool { return l.recorded }) + h.count(func(l *historyLog) bool { return l.waiting })
	if h.period != "monthly" || !h.there {
		h.floor, h.there = max(h.floor, all), true
	}
	// The settings of the org arrive before the start has read its spend, or after.
	plugin.RequireSpendSeed()
	first := h.r.IntN(2) == 0
	if first {
		h.reseed(s)
	}
	if !first || plugin.SeedsEveryOrgIn(h.period) {
		summary := h.read(s)
		seedOrgSpend(plugin, h.store, h.period, recountOrg, summary)
		s.seededInDoubt(summary)
	}
	plugin.MarkSpendSeeded()
	if !first {
		h.reseed(s)
	}
}

// reseed reads the org's spend for its settings, as orgReseeder does: what is recorded
// counts at once.
func (h *history) reseed(s *spendSeeder) {
	s.budgetPlugin.SeedOrgFromSummary(recountOrg, h.summary(h.count(func(l *historyLog) bool { return l.recorded })))
	var summary *tenant.SpendSummary
	s.budgetPlugin.ReseedOrg(recountOrg, "", func(string) *tenant.SpendSummary { summary = h.read(s); return summary })
	s.seededInDoubt(summary)
}

// settings gives a gateway that runs new settings for the org.
func (h *history) settings(g int) {
	h.reseed(h.gateways[g])
	h.did("settings%d", g)
}

func (h *history) call(g int, held bool) {
	h.logs = append(h.logs, &historyLog{memory: g, held: held})
	id := fmt.Sprint("req-", len(h.logs))
	rc := &models.RequestContext{RequestID: id, Model: "m", Metadata: map[string]string{tenant.MetadataKeyOrgID: recountOrg, "cost": "1"}}
	h.gateways[g].budgetPlugin.ProcessResponse(context.Background(), rc)
	h.gateways[g].waiting.doubts.Logged(logspool.SpendLine{Org: recountOrg, Model: "m", RequestID: id, Cost: 1, StartedAt: time.Now()})
	if h.active {
		h.floor, h.there = h.floor+1, true
	}
	h.did("call%d", g)
}

// send sends what a gateway has in memory, with one of four ends.
func (h *history) send(g int, heldToo bool) {
	how := h.r.IntN(4)
	for _, l := range h.logs {
		if l.memory != g || l.held && !heldToo {
			continue
		}
		l.memory = -1
		l.recorded = how <= 1
		l.waiting = how >= 1 // 1: the answer was lost, 2: a server error, 3: refused
		l.unsure = how == 1 || how == 2
	}
	h.did("send%d/%d", g, how)
}

// stop ends a gateway. With kill, what it had in memory is lost.
func (h *history) stop(g int, kill bool) {
	if !kill {
		h.send(g, true)
	}
	for _, l := range h.logs {
		if l.memory == g {
			l.memory = -1
		}
	}
	h.did("stop%d/kill %v", g, kill)
}

func (h *history) deliver() {
	for _, l := range h.logs {
		if l.waiting {
			l.recorded, l.waiting, l.unsure = true, false, false
		}
	}
	h.did("deliver")
}

// recount is a second read (spendSeeder.recountPeriod), with calls and sends of all
// gateways before and after the answer.
func (h *history) recount(g int) {
	s := h.gateways[g]
	h.deliver()
	if len(s.waiting.doubts.open()) == 0 {
		return
	}
	meanwhile := func() {
		for range h.r.IntN(5) {
			if other := h.r.IntN(3); h.r.IntN(3) < 2 {
				h.call(other, other == g)
			} else if other != g {
				h.send(other, false)
			}
		}
	}
	s.waiting.doubts.cut(h.period)
	h.send(g, false)
	meanwhile()
	held := h.r.IntN(3) > 0
	if !held { // the hold ended before the read
		h.send(g, true)
	}
	now := h.summary(h.count(func(l *historyLog) bool { return l.recorded || l.waiting && !l.unsure }))
	doubt := h.count(func(l *historyLog) bool { return l.waiting && l.unsure }) > 0
	meanwhile()
	inDoubt := func(string) bool { return doubt }
	s.floorShared(h.period, now, []string{recountOrg}, inDoubt, held)
	settled, _ := s.waiting.doubts.settle(h.period, now, inDoubt, lostLogs{}, held)
	for _, id := range settled {
		s.correct(id, false)
	}
	for _, l := range h.logs {
		l.held = false
	}
	h.did("recount%d/held %v", g, held)
}

// lostAnswers counts the commands that ended without an answer of Redis. A count that
// Redis did not book or tell in time is not wrong.
type lostAnswers struct{ atomic.Int64 }

func (u *lostAnswers) see(err error) error {
	var reply redis.Error
	if err != nil && !errors.As(err, &reply) {
		u.Add(1)
	}
	return err
}

func (u *lostAnswers) DialHook(next redis.DialHook) redis.DialHook { return next }

func (u *lostAnswers) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error { return u.see(next(ctx, cmd)) }
}

func (u *lostAnswers) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error { return u.see(next(ctx, cmds)) }
}

// The counter that gateways share in Redis has every call, whatever they do in whatever
// order, and never more than it had without the corrections. One of the default period
// that was there before the calls is exact.
func TestASharedCounterHasEveryCall(t *testing.T) {
	const parts, histories = 10, 300
	c, prefix := seedRedis(t)
	lost := &lostAnswers{}
	c.Redis().AddHook(lost)
	before := slog.Default()
	slog.SetDefault(slog.New(slog.DiscardHandler))
	t.Cleanup(func() { slog.SetDefault(before) })
	for part := range parts {
		t.Run(fmt.Sprint(part), func(t *testing.T) {
			t.Parallel()
			for n := range histories {
				id := part*histories + n
				// The same history again, with keys of its own, while Redis leaves commands
				// without an answer. A wrong count is wrong each time.
				for try, end := 0, time.Now().Add(time.Minute); ; try++ {
					h := &history{t: t, r: rand.New(rand.NewPCG(uint64(id), 1)), store: redisstate.NewBudgetStore(c.WithOwnBreaker(), fmt.Sprintf("%s%d:%d:", prefix, id, try)),
						tenants: tenant.NewStore(), period: []string{"monthly", "daily"}[id%2]}
					lostBefore := lost.Load()
					wrong := h.run(id%4 < 2)
					if lost.Load() == lostBefore {
						if wrong != "" {
							t.Fatal(wrong)
						}
						break
					}
					if time.Now().After(end) {
						t.Fatalf("Redis left commands without an answer for a minute. The last count: %q", wrong)
					}
				}
			}
		})
	}
}

// run says what is wrong with the count, if anything.
func (h *history) run(budgetFirst bool) (wrong string) {
	setBudget := func() {
		if err := h.tenants.Set(recountOrg, &tenant.OrgConfig{Budgets: blocking(1e6, h.period)}); err != nil {
			h.t.Fatal(err)
		}
		h.active = true
	}
	if budgetFirst {
		setBudget()
	}
	restart := func() {
		for g := range h.gateways {
			h.start(g)
		}
	}
	restart()
	for range h.r.IntN(12) + 1 {
		h.call(h.r.IntN(3), false)
	}
	for g := range h.gateways {
		h.send(g, false)
	}
	if !budgetFirst {
		setBudget()
	}
	restart()
	for step := 0; step < 40; step++ {
		switch g := h.r.IntN(3); h.r.IntN(11) {
		case 0, 1, 2, 3:
			h.call(g, false)
		case 4, 5, 6:
			h.send(g, false)
		case 7:
			h.stop(g, h.r.IntN(2) == 0)
			h.start(g)
		case 8:
			h.recount(g)
		case 9:
			h.settings(g)
		case 10:
			h.deliver()
		}
		counted, _, ok := h.store.GetSpend(recountOrg, "org", "", h.period)
		spent := float64(len(h.logs))
		if exact := budgetFirst && h.period == "monthly"; !ok || counted < spent || counted > max(h.floor, spent) || exact && counted != spent {
			return fmt.Sprintf("%s budget, first %v: Redis counts %v (answered: %v) of %v calls, and %v without the corrections: %v", h.period, budgetFirst, counted, ok, spent, h.floor, h.steps)
		}
	}
	return ""
}
