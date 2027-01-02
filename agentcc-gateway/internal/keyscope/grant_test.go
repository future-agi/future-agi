package keyscope

import (
	"math"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// FA-3: a per-deployment grant's budget (period "grant") covers the grant's
// whole life. It never resets, and a store it cannot read refuses.

func TestGrantBudgetParsesAndNeverResets(t *testing.T) {
	b, ok := ParseBudget(map[string]string{MetaBudgetLimitUSD: "2.5", MetaBudgetPeriod: "grant"})
	if !ok || !b.Valid() || b.LimitMicros != 2_500_000 || b.Period != "grant" {
		t.Fatalf("ParseBudget(grant) = %+v %v", b, ok)
	}
	first := b.PeriodStart(time.Date(2026, 10, 31, 23, 59, 0, 0, time.UTC))
	for _, at := range []time.Time{
		time.Date(2026, 11, 1, 0, 0, 1, 0, time.UTC), // past 00:00 UTC and a month boundary
		time.Date(2027, 1, 4, 0, 0, 0, 0, time.UTC),  // a new year, a Monday
	} {
		if got := b.PeriodStart(at); !got.Equal(first) {
			t.Errorf("a grant's period starts at %s at %s, at %s before", got, at, first)
		}
	}
	err := ErrBudgetExhausted("key_9", b, 2_500_000, time.Now())
	meta, _ := err.Metadata.(models.PaymentMeta)
	if err.Code != CodeBudgetExhausted || meta.Scope != "key:key_9" || meta.ResetsAt != nil {
		t.Fatalf("a grant's refusal %s %+v, want %s, scope key:key_9 and no resets_at", err.Code, meta, CodeBudgetExhausted)
	}
}

// An unknown period still fails closed, including near-misses of "grant".
func TestUnknownPeriodsStillFailClosed(t *testing.T) {
	for _, period := range []string{"Grant", " grant", "grant,monthly", "lifetime", "total", ""} {
		b, ok := ParseBudget(map[string]string{MetaBudgetLimitUSD: "5", MetaBudgetPeriod: period})
		if !ok || b.Valid() || !b.Exhausted(0) {
			t.Errorf("period %q: %+v %v, want an unreadable budget that refuses", period, b, ok)
		}
	}
}

// recordingShared is a shared store that records the periods it is asked
// for and can be down.
type recordingShared struct {
	up, recordDown bool
	periods        []string
	usd            float64
}

func (r *recordingShared) RecordSpendOnce(_, _, _, _, period, _ string, cost float64) (float64, bool) {
	r.periods = append(r.periods, period)
	if !r.up || r.recordDown {
		return -1, false
	}
	r.usd += cost
	return r.usd, true
}

func (r *recordingShared) GetSpend(_, _, _, period string) (float64, map[string]float64, bool) {
	r.periods = append(r.periods, period)
	return r.usd, nil, r.up
}

func (r *recordingShared) Available() bool { return r.up }

func TestGrantSpendUsesTheStoresWholeLifeCounter(t *testing.T) {
	grant, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "grant"})
	shared := &recordingShared{up: true}
	s := NewSpend(shared)
	t0 := time.Date(2026, 10, 31, 23, 0, 0, 0, time.UTC)
	s.Record("org", "key_1", grant, 400_000, t0)
	if got := s.Spent("org", "key_1", grant, t0.AddDate(0, 2, 0)); got != 400_000 {
		t.Fatalf("spent %d two months on, want 400000", got)
	}
	for _, p := range shared.periods {
		if p != "total" { // the shared store's period with no reset and no TTL
			t.Fatalf("the shared store was asked for period %q, want total", p)
		}
	}
	// Without a shared store, the replica's own count never resets either.
	local := NewSpend(nil)
	local.Record("org", "key_1", grant, 400_000, t0)
	if got := local.Spent("org", "key_1", grant, t0.AddDate(0, 1, 1)); got != 400_000 {
		t.Fatalf("local spend %d a month on, want 400000", got)
	}
}

// A grant's counter cannot be read: the grant refuses rather than counting
// from this replica's own (possibly empty) count.
func TestGrantSpendFailsClosedWhenTheStoreIsDown(t *testing.T) {
	grant, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "grant"})
	s := NewSpend(&recordingShared{up: false})
	if spent := s.Spent("org", "key_1", grant, time.Now()); !grant.Exhausted(spent) {
		t.Fatalf("a grant whose store is down was let through (spent %d)", spent)
	}
	monthly, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "monthly"})
	if spent := s.Spent("org", "key_1", monthly, time.Now()); monthly.Exhausted(spent) {
		t.Fatal("a monthly budget whose store is down now refuses; it counted locally before")
	}
}

// A grant's charge the shared store failed to take is not lost: reads count
// it until a later charge carries it to the store.
func TestGrantChargeTheStoreMissedIsKept(t *testing.T) {
	grant, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "grant"})
	shared := &recordingShared{up: true, usd: 0.5}
	s := NewSpend(shared)
	shared.recordDown = true
	s.Record("org", "key_1", grant, 400_000, time.Now())
	if got := s.Spent("org", "key_1", grant, time.Now()); got != 900_000 {
		t.Fatalf("spent %d after a charge the store missed, want 900000", got)
	}
	shared.recordDown = false
	s.Record("org", "key_1", grant, 100_000, time.Now())
	if shared.usd != 1.0 {
		t.Fatalf("the store holds $%v, want $1 (the missed charge carried over)", shared.usd)
	}
	if got := s.Spent("org", "key_1", grant, time.Now()); got != 1_000_000 || !grant.Exhausted(got) {
		t.Fatalf("spent %d once carried over, want 1000000 and exhausted", got)
	}
}

// A grant refused because its store cannot be read says so, rather than
// that its whole budget is spent.
func TestGrantRefusalOnAnUnreadableStoreSaysSo(t *testing.T) {
	grant, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "grant"})
	spent := NewSpend(&recordingShared{up: false}).Spent("org", "key_1", grant, time.Now())
	if spent != math.MaxInt64 {
		t.Fatalf("spent %d on an unreadable store, want the unreadable mark", spent)
	}
	if msg := ErrBudgetExhausted("key_1", grant, spent, time.Now()).Message; strings.Contains(msg, "spent") || !strings.Contains(msg, "cannot be read") {
		t.Fatalf("refusal on an unreadable store: %q", msg)
	}
}

// Keep the unreadable-budget wording distinct from a spent-budget refusal:
// callers read "cannot be read" to tell a broken spend store from a spent cap.
func TestBudgetRefusalMessageDistinguishesUnreadableFromSpent(t *testing.T) {
	now := time.Date(2026, 10, 31, 12, 0, 0, 0, time.UTC)

	invalidBudget, ok := ParseBudget(map[string]string{
		MetaBudgetLimitUSD: "not-a-number",
		MetaBudgetPeriod:   PeriodGrant,
	})
	if !ok || invalidBudget.Valid() {
		t.Fatalf("ParseBudget(invalid) = %+v %v, want unreadable budget", invalidBudget, ok)
	}
	grantBudget, ok := ParseBudget(map[string]string{
		MetaBudgetLimitUSD: "5",
		MetaBudgetPeriod:   PeriodGrant,
	})
	if !ok || !grantBudget.Valid() {
		t.Fatalf("ParseBudget(grant) = %+v %v, want valid grant budget", grantBudget, ok)
	}

	unreadableCases := []struct {
		name   string
		budget Budget
		spent  int64
	}{
		{name: "invalid_metadata", budget: invalidBudget, spent: 0},
		{name: "unreadable_store", budget: grantBudget, spent: SpentUnreadable},
	}
	for _, tc := range unreadableCases {
		err := ErrBudgetExhausted("key_1", tc.budget, tc.spent, now)
		if err.Status != 402 || err.Code != CodeBudgetExhausted {
			t.Fatalf("%s: got status=%d code=%q, want 402 %q", tc.name, err.Status, err.Code, CodeBudgetExhausted)
		}
		if !strings.Contains(err.Message, "cannot be read") {
			t.Errorf("%s: message %q does not contain %q", tc.name, err.Message, "cannot be read")
		}
	}

	for _, period := range []string{PeriodGrant, PeriodDaily, PeriodWeekly, PeriodMonthly} {
		b, ok := ParseBudget(map[string]string{
			MetaBudgetLimitUSD: "5",
			MetaBudgetPeriod:   period,
		})
		if !ok || !b.Valid() {
			t.Fatalf("ParseBudget(%s) = %+v %v, want valid", period, b, ok)
		}
		err := ErrBudgetExhausted("key_1", b, b.LimitMicros, now)
		if err.Status != 402 || err.Code != CodeBudgetExhausted {
			t.Fatalf("spent_%s: got status=%d code=%q, want 402 %q", period, err.Status, err.Code, CodeBudgetExhausted)
		}
		if strings.Contains(strings.ToLower(err.Message), "cannot be read") {
			t.Errorf("spent_%s: message %q must not contain %q", period, err.Message, "cannot be read")
		}
	}
}

func (r *recordingShared) RecordLateSpend(id, org, level, key, period, model string, cost float64) bool {
	_, ok := r.RecordSpendOnce(id, org, level, key, period, model, cost)
	return ok
}
