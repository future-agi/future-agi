package logspool

import (
	"context"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// PeriodStart is the start (UTC) of the budget period t falls in, as the
// control plane's spend summary computes it (spend_summary.py _period_start):
// daily from midnight, weekly from Monday, monthly from the 1st, total from
// the beginning; anything else is monthly.
func PeriodStart(period string, t time.Time) time.Time {
	t = t.UTC()
	day := time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, time.UTC)
	switch period {
	case "daily":
		return day
	case "weekly":
		return day.AddDate(0, 0, -((int(day.Weekday()) + 6) % 7))
	case "total":
		return time.Time{}
	default:
		return time.Date(t.Year(), t.Month(), 1, 0, 0, 0, 0, time.UTC)
	}
}

// PeriodEnd is the end of the period that starts at start.
func PeriodEnd(period string, start time.Time) time.Time {
	switch period {
	case "daily":
		return start.AddDate(0, 0, 1)
	case "weekly":
		return start.AddDate(0, 0, 7)
	case "total":
		return time.Time{}
	default:
		return start.AddDate(0, 1, 0)
	}
}

// Spend is the spool's spend for one budget period, grouped as the control
// plane's spend summary groups (by org; within it by key name, user id and
// model). A spend line's KeyID holds the key's name (auth_key_name).
type Spend struct {
	Orgs map[string]*tenant.OrgSpendSummary
}

func (x *Spend) add(org, keyID, userID, model string, cost float64) {
	if org == "" || cost <= 0 {
		return
	}
	if x.Orgs == nil {
		x.Orgs = map[string]*tenant.OrgSpendSummary{}
	}
	o := x.Orgs[org]
	if o == nil {
		o = &tenant.OrgSpendSummary{PerKey: map[string]float64{}, PerUser: map[string]float64{}, PerModel: map[string]float64{}}
		x.Orgs[org] = o
	}
	o.TotalSpend += cost
	if keyID != "" {
		o.PerKey[keyID] += cost
	}
	if userID != "" {
		o.PerUser[userID] += cost
	}
	if model != "" {
		o.PerModel[model] += cost
	}
}

// Empty reports whether x holds no spend.
func (x *Spend) Empty() bool { return x == nil || len(x.Orgs) == 0 }

// Raw is the spool's spend at one moment: the spend lines of the batches that
// waited, and the tombstones of dropped batches for the period that held that
// moment.
type Raw struct {
	// waiting are the batches as Waiting names them, oldest first, and lines the
	// spend of each: none for one that cannot be read or whose MAC is wrong.
	waiting []string
	lines   map[string][]SpendLine
	// Unsure is set when the webhook may have one of them (Batch.Unsure).
	Unsure bool
	// dropped are the batches that left the spool undelivered before that
	// moment: their spend is in Tombs.
	dropped   []string
	Tombs     map[string]float64
	TombStart time.Time
}

// snapshotBatches is how many batches Snapshot reads at a time. Each comes with
// its logs, and all of them together can be as large as the spool.
const snapshotBatches = 4

// snapshot is the Snapshot of a store. look is what the store holds at one
// moment, without the spend of the batches, and read the spend of the batches
// with these names, but for those whose content is not there. Each batch is read
// once and only its spend is kept: those that last has are not read again. A batch
// that is delivered while the spend summary is read may be in the summary or not:
// see Delivered.
func snapshot(ctx context.Context, last *Raw, look func(context.Context) (*Raw, error),
	read func(ctx context.Context, names []string) (map[string][]SpendLine, error)) (*Raw, error) {
	var known, lost map[string][]SpendLine
	if last != nil {
		known = last.lines
	}
	for {
		r, err := look(ctx)
		if err != nil {
			return nil, err
		}
		r.lines = map[string][]SpendLine{}
		var unread []string
		for _, name := range r.waiting {
			if lines, ok := known[name]; ok {
				r.lines[name] = lines
			} else if _, ok := lost[name]; ok {
				r.lines[name] = nil // it waits still, so its content is lost
			} else {
				unread = append(unread, name)
			}
		}
		if len(unread) == 0 {
			return r, nil
		}
		known, lost = r.lines, map[string][]SpendLine{}
		for names := range slices.Chunk(unread, snapshotBatches) {
			lines, err := read(ctx, names)
			if err != nil {
				return nil, err
			}
			for _, name := range names {
				if _, ok := lines[name]; !ok {
					lost[name] = nil
				}
			}
			maps.Copy(known, lines)
		}
		// Batches can have left the spool meanwhile, so it looks again.
	}
}

// countedSpend is the spend of a batch that counts: none when its MAC is wrong.
func countedSpend(b *Batch, keys [][]byte) []SpendLine {
	if b == nil || !b.Verify(keys...) {
		return nil
	}
	return b.Spend
}

// Delivered reports whether a batch that waited before r was read (Waiting) has
// been delivered since, wholly or in part: it waits no more under that name, and
// its spend is not kept in Tombs.
func (r *Raw) Delivered(before []string) bool {
	return slices.ContainsFunc(before, func(name string) bool {
		_, waits := r.lines[name]
		return !waits && !slices.Contains(r.dropped, name)
	})
}

// Oldest is when the first of r's requests started, now if there is none.
func (r *Raw) Oldest(now time.Time) time.Time {
	for _, lines := range r.lines {
		for _, l := range lines {
			if l.StartedAt.Before(now) {
				now = l.StartedAt
			}
		}
	}
	return now
}

// Spend is X for the budget period that starts at periodStart: the lines of
// requests that started in it, and the tombstones when they are that period's. A
// request that two batches have counts once.
func (r *Raw) Spend(period string, periodStart time.Time) *Spend {
	return r.spend("", period, periodStart)
}

// OrgSpend is Spend of one org.
func (r *Raw) OrgSpend(org, period string, periodStart time.Time) *Spend {
	return r.spend(org, period, periodStart)
}

func (r *Raw) spend(org, period string, periodStart time.Time) *Spend {
	x := &Spend{}
	if r == nil {
		return x
	}
	type request struct{ org, id string }
	seen := map[request]bool{}
	for _, id := range r.waiting {
		for _, l := range r.lines[id] {
			if org != "" && l.Org != org || period != "total" && l.StartedAt.Before(periodStart) || seen[request{l.Org, l.RequestID}] {
				continue
			}
			seen[request{l.Org, l.RequestID}] = true
			x.add(l.Org, l.KeyID, l.UserID, l.Model, l.Cost)
		}
	}
	if period == "total" || r.TombStart.Equal(periodStart) {
		for field, cost := range r.Tombs {
			parts := strings.SplitN(field, fieldSep, 4)
			if len(parts) != 4 || org != "" && parts[0] != org {
				continue
			}
			x.add(parts[0], parts[1], parts[2], parts[3], cost)
		}
	}
	return x
}

// Merge returns the spend summary S' = S + X, per org and within it per key,
// user and model. Orgs only X knows are added: the summary leaves out orgs
// with no recorded spend. S may be nil (the control plane could not be
// read): S' is then X alone, for the period that starts at periodStart.
func Merge(s *tenant.SpendSummary, x *Spend, period string, periodStart time.Time) *tenant.SpendSummary {
	out := &tenant.SpendSummary{Period: period, PeriodStart: periodStart.Format(time.RFC3339), Orgs: map[string]tenant.OrgSpendSummary{}}
	if s != nil {
		out.Period, out.PeriodStart = s.Period, s.PeriodStart
		for org, o := range s.Orgs {
			out.Orgs[org] = tenant.OrgSpendSummary{TotalSpend: o.TotalSpend, PerKey: clone(o.PerKey),
				PerUser: clone(o.PerUser), PerModel: clone(o.PerModel),
				PerTeam: clone(o.PerTeam), PerTag: clone(o.PerTag)}
		}
	}
	if x.Empty() {
		return out
	}
	for org, xo := range x.Orgs {
		o := out.Orgs[org]
		o.TotalSpend += xo.TotalSpend
		o.PerKey = addInto(o.PerKey, xo.PerKey)
		o.PerUser = addInto(o.PerUser, xo.PerUser)
		o.PerModel = addInto(o.PerModel, xo.PerModel)
		out.Orgs[org] = o
	}
	return out
}

func clone(m map[string]float64) map[string]float64 {
	out := make(map[string]float64, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

func addInto(dst, src map[string]float64) map[string]float64 {
	if dst == nil {
		dst = make(map[string]float64, len(src))
	}
	for k, v := range src {
		dst[k] += v
	}
	return dst
}

// SummaryPeriodStart is the period start the control plane's summary names,
// else the one PeriodStart computes for now.
func SummaryPeriodStart(s *tenant.SpendSummary, period string, now time.Time) time.Time {
	if s != nil && s.PeriodStart != "" {
		if t, err := time.Parse(time.RFC3339, s.PeriodStart); err == nil {
			return t.UTC()
		}
		if t, err := time.Parse("2006-01-02T15:04:05.999999-07:00", s.PeriodStart); err == nil {
			return t.UTC()
		}
	}
	return PeriodStart(period, now)
}
