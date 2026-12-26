package middleware

import (
	"context"
	"testing"
	"testing/synctest"
	"time"
)

func TestTheBodyBudgetLendsWhatNoBodyNeeds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const mib = 1 << 20
		budget := NewBodyBudget(100*mib, 25*mib, 0, 0)
		b, loan := budget.tracker, budget.Loan(1<<40, 2)
		lend := func(bodies int64) bool { return loan.Lend(bodies * mib * plannedPerByte) }
		add := func(n int64) (waited, ok bool) {
			return b.add(context.Background(), bodyTenant{key: "a"}, n*mib, 0)
		}
		if lend(51) || !lend(40) || lend(11) || !lend(10) {
			t.Fatal("the budget lends half of itself and no more")
		}
		if most := budget.Loan(1<<40, 3); !most.Lend(25*mib*plannedPerByte) || most.Lend(mib) || lend(1) {
			t.Fatal("the loans of a budget count together")
		}
		loan.GiveBack(35 * mib * plannedPerByte)
		if waited, ok := add(60); waited || !ok {
			t.Fatal("a body found no room beside the loan")
		}
		if lend(1) {
			t.Fatal("the budget lends what a body needs")
		}
		if loan.Wanted() {
			t.Fatal("no body waits")
		}

		start := time.Now()
		time.AfterFunc(bodyBudgetWait/2, func() {
			if !loan.Wanted() || lend(1) {
				t.Error("a body waits, and the budget lends")
			}
			loan.GiveBack(40 * mib * plannedPerByte)
		})
		if waited, ok := add(40); !waited || !ok || time.Since(start) != bodyBudgetWait/2 {
			t.Errorf("a body got the loan back after %v: %t", time.Since(start), ok)
		}
		b.release(bodyTenant{key: "a"}, 100*mib)
		if b.total != 0 || b.lent != 0 || len(b.byOrg) != 0 {
			t.Errorf("%d in use at the end, %d lent", b.total, b.lent)
		}
		for name, budget := range map[string]*BodyBudget{"no budget": nil, "no total": NewBodyBudget(0, mib, 0, 0)} {
			if budget.Loan(mib, 2) != nil {
				t.Errorf("%s: a loan", name)
			}
		}
		if small := budget.Loan(20*mib, 2); !small.Lend(10*mib) || small.Lend(1) {
			t.Error("the loan has no limit of its own")
		}
	})
}
