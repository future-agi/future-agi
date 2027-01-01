package main

// A period with too many requests for one answer of the control plane is read in
// pieces. Only its own blocking budgets wait meanwhile, and a try that fails is
// followed by one that goes on from the last piece.

import (
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// longTotal makes the total of all orgs, and that of org "long", too long for one
// answer. The parts of it are asked for in order; status answers one itself.
func longTotal(plane *periodPlane, status func(read, part string) int) (parts func(read string) []string) {
	asked := map[string][]string{}
	plane.part = func(read, part string) int {
		if read != "total" && read != "total long" {
			return 0
		}
		if part == "" {
			return http.StatusGatewayTimeout
		}
		asked[read] = append(asked[read], part)
		return status(read, part)
	}
	return func(read string) []string {
		plane.mu.Lock()
		defer plane.mu.Unlock()
		return slices.Clone(asked[read])
	}
}

// aMonthAgo is in a completely settled past month (two months before the current
// one, so SpendReader never clamps its upper bound at settled during the first
// hour of the 1st of a month), and partOf the part of a total that has it.
func aMonthAgo() time.Time {
	now := time.Now().UTC()
	return time.Date(now.Year(), now.Month()-2, 10, 12, 0, 0, 0, time.UTC)
}

func partOf(t time.Time) string {
	month := time.Date(t.Year(), t.Month(), 1, 0, 0, 0, 0, time.UTC)
	return "[" + month.Format(time.RFC3339) + "," + month.AddDate(0, 1, 0).Format(time.RFC3339) + ")"
}

func startLongGateway(t *testing.T, plane *periodPlane) *restartedGateway {
	t.Helper()
	orgs := map[string]*tenant.BudgetsConfig{
		"long": blocking(5, "total"), "other": blocking(5, "total"), "daily": blocking(5, "daily"), "monthly": blocking(50, "monthly"),
	}
	// 3 of long's 6 were spent long ago: neither half uses its budget up.
	plane.spent["long"], plane.spent["other"] = 3, 1
	plane.past = []pastCall{{"long", aMonthAgo().AddDate(-1, 0, 0), 1}, {"long", aMonthAgo(), 2}}
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, orgs)
	for org := range orgs { // the settings of each org have arrived
		g.orgs.orgChanged(org)
	}
	return g
}

// The part of last month fails twice. Until it is read, a call held to the total
// of this org waits, and no other one.
func TestALongPeriodWhoseReadFailsTwiceIsReadByTheThirdTry(t *testing.T) {
	plane := newPeriodPlane(t)
	failing, failures := partOf(aMonthAgo()), map[string]int{}
	parts := longTotal(plane, func(read, part string) int {
		if part == failing && failures[read] < 2 {
			failures[read]++
			return http.StatusServiceUnavailable
		}
		return 0
	})
	g := startLongGateway(t, plane)
	g.waitForCall("other", "served")
	g.want("while the total is not read", map[string]string{"long": heldCall, "daily": spentCall, "monthly": "served"})
	g.waitForCall("long", spentCall)
	g.waitForTheEnd()

	for _, read := range []string{"total", "total long"} {
		asked := parts(read)
		if len(asked) == 0 {
			continue // the other read was enough
		}
		for i, part := range asked {
			// The last part, and only it, has no end.
			settled := !strings.HasSuffix(part, ",)")
			if n := slices.Index(asked[i+1:], part); settled && n >= 0 && part != failing {
				t.Errorf("%s: %s was read, and then again", read, part)
			}
		}
	}
}

// An hour of the total is too long, so it is never read.
func TestALongPeriodThatIsNeverReadHoldsOnlyItsOwnBudget(t *testing.T) {
	plane := newPeriodPlane(t)
	old := aMonthAgo()
	parts := longTotal(plane, func(_, part string) int {
		since, until, _ := strings.Cut(strings.Trim(part, "[)"), ",")
		from, _ := time.Parse(time.RFC3339, since)
		to, err := time.Parse(time.RFC3339, until)
		if err == nil && !old.Before(from) && old.Before(to) {
			return http.StatusGatewayTimeout
		}
		return 0
	})
	g := startLongGateway(t, plane)
	g.waitForCall("other", "served")
	hour := "[" + old.Format(time.RFC3339) + "," + old.Add(time.Hour).Format(time.RFC3339) + ")"
	waitFor(t, "three tries of the hour", 20*time.Second, func() bool {
		n := 0
		for _, part := range parts("total long") {
			if part == hour {
				n++
			}
		}
		return n >= 3
	})
	g.want("while the total cannot be read", map[string]string{"long": heldCall, "other": "served", "daily": spentCall, "monthly": "served"})
	g.wantHold(true, "control plane unreachable (total budgets)")
}

// A request log from last month waits in Redis while the first try reads the
// total, and is delivered before the second. It is in what the first try read of
// that month neither, so that part is read again.
func TestALogDeliveredBetweenTwoTriesOfALongPeriodIsCounted(t *testing.T) {
	redis, deliver, _ := waitingCallsOf(t, aMonthAgo())
	plane := newPeriodPlane(t)
	plane.spent[waitingOrg] = 1
	fail := true
	longTotal(plane, func(read, part string) int {
		if read == "total" && strings.HasSuffix(part, ",)") && fail { // the last part
			fail = false
			deliver()
			plane.past = append(plane.past, pastCall{waitingOrg, aMonthAgo(), 4})
			return http.StatusServiceUnavailable
		}
		return 0
	})
	g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"},
		map[string]*tenant.BudgetsConfig{waitingOrg: blocking(5, "total")})
	g.seeder.run()
	g.waitForCall(waitingOrg, spentCall)
	if got, _, _ := redis.counters.GetSpend(waitingOrg, "org", "", "total"); got != 5 {
		t.Errorf("the counter in Redis = %v, want 5", got)
	}
}
