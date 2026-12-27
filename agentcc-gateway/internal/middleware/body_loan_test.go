package middleware

import (
	"context"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

func TestTheBodyBudgetLendsWhatNoBodyNeeds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const mib = 1 << 20
		budget := NewBodyBudget(100*mib, 25*mib, 0, 0)
		b, loan, other := budget.tracker, budget.Loan(1<<40, 4), budget.Loan(1<<40, 6)
		lend := func(bodies int64) bool { return loan.Lend(bodies * mib * plannedPerByte) }
		add := func(n int64) (waited, ok bool) {
			return b.add(context.Background(), bodyTenant{key: "a"}, n*mib, 0)
		}
		if lend(51) || !lend(40) || lend(11) || !lend(10) {
			t.Fatal("the loan is half of the budget and no more")
		}
		if !other.Lend(37*mib*plannedPerByte) || other.Lend(mib*plannedPerByte) || lend(1) {
			t.Fatal("all loans together are seven eighths of the budget")
		}
		other.GiveBack(37 * mib * plannedPerByte)
		loan.GiveBack(10 * mib * plannedPerByte)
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
			if budget.Loan(mib, 4) != nil {
				t.Errorf("%s: a loan", name)
			}
		}
		if small := budget.Loan(20*mib, 4); !small.Lend(10*mib) || small.Lend(1) {
			t.Error("the loan has no limit of its own")
		}
	})
}

// A request that gets room at once or never is not refused because of a loan. The budget
// is over its limit then, and asks for the loan.
func TestALoanRefusesNoRequestThatCannotWait(t *testing.T) {
	const mib = 1 << 20
	never := WithBodyAlreadyRead(context.Background())
	for name, add := range map[string]func(b *BodyBudget) bool{
		"a body that is read already": func(b *BodyBudget) bool {
			_, ok := b.tracker.add(never, bodyTenant{key: "a"}, 60*mib, 0)
			return ok
		},
		"a part of a chunked body": func(b *BodyBudget) bool {
			_, ok := b.tracker.add(never, bodyTenant{key: "a"}, 60*mib, mib)
			return ok
		},
		"a batch": func(b *BodyBudget) bool {
			return b.tracker.addBatch(bodyTenant{key: "a"}, 45*mib, new(atomic.Int64))
		},
	} {
		t.Run(name, func(t *testing.T) {
			budget := NewBodyBudget(100*mib, 50*mib, 0, 0)
			loan, told := budget.Loan(1<<40, 7), 0
			loan.Notify(func() { told++ })
			if !loan.Lend(85*mib*plannedPerByte) || loan.Wanted() {
				t.Fatal("nothing is lent")
			}
			if !add(budget) {
				t.Fatal("refused because of the loan")
			}
			if !loan.Wanted() || loan.Lend(1) {
				t.Error("the budget is over its limit and does not want the loan back")
			}
			budget.tracker.tellBorrowers()
			if told == 0 {
				t.Error("nobody was told")
			}
			loan.GiveBack(85 * mib * plannedPerByte)
			if loan.Wanted() {
				t.Error("nothing is lent, and the budget wants it back")
			}
		})
	}
}

// Slow clients can keep a loan for longer than a body may wait. After bodyBudgetPriorityAfter
// the body gets in, and so it does not hold up others either.
func TestABodyDoesNotWaitForALoanUntilItIsRefused(t *testing.T) {
	defer func(wait time.Duration) { bodyBudgetWait = wait }(bodyBudgetWait)
	bodyBudgetWait = 3 * bodyBudgetPriorityAfter
	synctest.Test(t, func(t *testing.T) {
		const mib = 1 << 20
		budget := NewBodyBudget(100*mib, 25*mib, 0, 0)
		b, loan := budget.tracker, budget.Loan(1<<40, 4)
		if !loan.Lend(50 * mib * plannedPerByte) {
			t.Fatal("nothing is lent")
		}
		b.add(t.Context(), bodyTenant{key: "a"}, 10*mib, 0)
		time.AfterFunc(bodyBudgetPriorityAfter+time.Second, func() {
			if _, ok := b.add(WithBodyAlreadyRead(t.Context()), bodyTenant{key: "b"}, 5*mib, 0); !ok {
				t.Error("a request that cannot wait is refused behind the body")
			}
			if waited, ok := b.add(t.Context(), bodyTenant{key: "c"}, 5*mib, 0); waited || !ok {
				t.Error("a small body waits behind the body")
			}
		})
		start := time.Now()
		if waited, ok := b.add(t.Context(), bodyTenant{key: "a"}, 43*mib, 0); !waited || !ok || time.Since(start) != bodyBudgetPriorityAfter {
			t.Errorf("a body that waits for a loan: waited %t, ok %t, after %v", waited, ok, time.Since(start))
		}
		if !loan.Wanted() {
			t.Error("the budget is over its limit and does not want the loan back")
		}
		time.Sleep(bodyBudgetWait)
	})
}

func TestTheBudgetTellsWhenItLendsAgain(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const mib = 1 << 20
		budget := NewBodyBudget(100*mib, 50*mib, 0, 0)
		b, org := budget.tracker, bodyTenant{key: "a"}
		loan, other := budget.Loan(1<<40, 6), budget.Loan(1<<40, 6)
		var told atomic.Int32
		loan.Notify(func() { told.Add(1) })
		tells := func(what string, want bool) {
			t.Helper()
			synctest.Wait()
			if n := told.Swap(0); (n > 0) != want {
				t.Fatalf("%s: told %d times, want any: %t", what, n, want)
			}
		}
		b.add(t.Context(), org, 90*mib, 0)
		tells("a body, and nobody asked for a loan", false)
		if loan.Lend(20 * mib * plannedPerByte) {
			t.Fatal("no room, and a loan")
		}
		b.release(org, 80*mib)
		tells("a body ends", true)
		if !other.Lend(60*mib*plannedPerByte) || loan.Lend(60*mib*plannedPerByte) {
			t.Fatal("there is one loan of this size")
		}
		other.GiveBack(60 * mib * plannedPerByte)
		tells("another one gives back", true)
		loan.Lend(60 * mib * plannedPerByte)
		go b.add(t.Context(), org, 70*mib, 0)
		tells("a body waits", true)
		loan.GiveBack(60 * mib * plannedPerByte)
		synctest.Wait()
		b.release(org, 80*mib)
		if b.total != 0 {
			t.Errorf("%d in use at the end", b.total)
		}
	})
}

// The results of batches borrow from the same budget. The loan leaves them their part, and
// the budget wants it back when they grow.
func TestTheLoanAndTheResultsShareTheBudget(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const mib, body = 1 << 20, plannedPerByte << 20
		budget := NewBodyBudget(100*mib, 50*mib, 0, 0)
		budget.ResultsMayUse(0, 0, 1<<40, 0)
		loan, results := budget.Loan(1<<40, 7), &BatchRoom{budget: budget.tracker, org: bodyTenant{key: "b"}}
		var told atomic.Int32
		loan.Notify(func() { told.Add(1) })
		tells := func(what string, want bool) {
			t.Helper()
			synctest.Wait()
			if n := told.Swap(0); (n > 0) != want {
				t.Fatalf("%s: told %d times, want any: %t", what, n, want)
			}
		}

		results.Keep(40 * body)
		if !loan.Lend(60*body) || loan.Wanted() {
			t.Fatal("the results leave 60 MiB")
		}
		tells("results, and nobody asked for more", false)
		results.Keep(5 * body)
		if !loan.Wanted() {
			t.Fatal("loan and results are more than the budget")
		}
		tells("the results grow", true)
		loan.GiveBack(10 * body)
		if loan.Wanted() {
			t.Fatal("loan and results fit")
		}
		if loan.Lend(10 * body) {
			t.Fatal("the budget lends what results use")
		}
		tells("nothing changed", false)

		// A body alone gets in whatever batches keep, as without a loan.
		if waited, ok := budget.tracker.add(t.Context(), bodyTenant{key: "a"}, 45*mib, 0); waited || !ok {
			t.Fatal("a body alone waits for results")
		}
		budget.tracker.release(bodyTenant{key: "a"}, 45*mib)
		told.Store(0)
		loan.Lend(20 * body)
		results.Forget()
		tells("the results are gone", true)
		if !loan.Lend(20 * body) {
			t.Error("the room of the results is not lent")
		}

		loan.GiveBack(70 * body)
		loan.Lend(60 * body)
		loan.Lend(60 * body) // refused
		told.Store(0)
		if !budget.tracker.addBatch(bodyTenant{key: "b"}, 45*mib, new(atomic.Int64)) {
			t.Fatal("a batch is refused because of the loan")
		}
		tells("a batch gets in beside the loan", true)
	})
}
