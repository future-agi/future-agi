package tenant

// A budget period can hold more requests than the control plane adds up within
// the time of one answer. It is then read in pieces, each with that time of its
// own, and a read that is cut off goes on from the last piece it finished.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
)

// call is a request that the control plane has recorded.
type call struct {
	org     string
	started time.Time
	spent   float64
}

// piecePlane is a control plane that adds up at most most calls within the time
// of one answer.
type piecePlane struct {
	*httptest.Server
	mu    sync.Mutex
	calls []call
	most  int
	// before answers a request itself when it returns a status other than 0, and
	// whole ignores since and until, as a control plane that predates them does.
	before func(since, until string) int
	whole  bool
	ahead  time.Duration // of the gateway's clock
	asked  []string      // "<since> <until>", with - for no bound
}

func newPiecePlane(t *testing.T, most int, calls ...call) *piecePlane {
	t.Helper()
	p := &piecePlane{most: most, calls: calls}
	p.Server = httptest.NewServer(http.HandlerFunc(p.answer))
	t.Cleanup(p.Close)
	return p
}

func (p *piecePlane) answer(w http.ResponseWriter, r *http.Request) {
	p.mu.Lock()
	defer p.mu.Unlock()
	q := r.URL.Query()
	bound := func(name string) (time.Time, string) {
		at, err := time.Parse(time.RFC3339, q.Get(name))
		if err != nil {
			return time.Time{}, "-"
		}
		return at, at.Format("2006-01-02T15")
	}
	since, sinceName := bound("since")
	until, untilName := bound("until")
	p.asked = append(p.asked, sinceName+" "+untilName)
	if p.before != nil {
		if status := p.before(sinceName, untilName); status != 0 {
			w.WriteHeader(status)
			return
		}
	}
	start := budget.PeriodStart(q.Get("period"), time.Now().Add(p.ahead).UTC())
	orgs, counted := map[string]OrgSpendSummary{}, 0
	for _, c := range p.calls {
		if c.started.Before(start) || q.Has("org_id") && c.org != q.Get("org_id") ||
			!p.whole && (c.started.Before(since) || !until.IsZero() && !c.started.Before(until)) {
			continue
		}
		counted++
		orgs[c.org] = *addSpend(&SpendSummary{Orgs: map[string]OrgSpendSummary{c.org: orgs[c.org]}}, &SpendSummary{Orgs: map[string]OrgSpendSummary{
			c.org: {TotalSpend: c.spent, PerKey: map[string]float64{"key of " + c.org: c.spent}, PerModel: map[string]float64{"m": c.spent}},
		}}).org(c.org)
	}
	if counted > p.most {
		w.WriteHeader(http.StatusGatewayTimeout)
		return
	}
	result := map[string]any{"period": q.Get("period"), "period_start": start.Format(time.RFC3339), "orgs": orgs}
	for _, name := range []string{"since", "until"} {
		if q.Has(name) && !p.whole {
			result[name] = q.Get(name)
		}
	}
	_ = json.NewEncoder(w).Encode(map[string]any{"status": true, "result": result})
}

func (s *SpendSummary) org(id string) *OrgSpendSummary {
	org := s.Orgs[id]
	return &org
}

// requests is what was asked since the last time.
func (p *piecePlane) requests() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	asked := p.asked
	p.asked = nil
	return asked
}

func (p *piecePlane) set(change func()) {
	p.mu.Lock()
	defer p.mu.Unlock()
	change()
}

// record adds n calls of org that started at at and cost 1 each.
func (p *piecePlane) record(org string, at time.Time, n int) {
	p.set(func() {
		for range n {
			p.calls = append(p.calls, call{org, at, 1})
		}
	})
}

func longAgo(ago time.Duration) func(context.Context) time.Time {
	return func(context.Context) time.Time { return time.Now().Add(-ago) }
}

// wantSpend fails unless s is what the plane recorded of the period for org, or
// for every org.
func (p *piecePlane) wantSpend(t *testing.T, s *SpendSummary, err error, period, org string) {
	t.Helper()
	if err != nil || s == nil {
		t.Fatalf("the %s spend was not read: %v", period, err)
	}
	if !s.CurrentAt(time.Now()) || s.Period != period {
		t.Errorf("the summary is of %s from %s, want the current %s one", s.Period, s.PeriodStart, period)
	}
	want := map[string]float64{}
	p.set(func() {
		start := budget.PeriodStart(period, time.Now().UTC())
		for _, c := range p.calls {
			if !c.started.Before(start) && (org == "" || org == c.org) {
				want[c.org] += c.spent
			}
		}
	})
	if len(s.Orgs) != len(want) {
		t.Errorf("%d orgs, want %d", len(s.Orgs), len(want))
	}
	for id, spent := range want {
		got := s.Orgs[id]
		for name, v := range map[string]float64{"total": got.TotalSpend, "key": got.PerKey["key of "+id], "model": got.PerModel["m"]} {
			if math.Abs(v-spent) > 1e-9 {
				t.Errorf("%s spent %v by %s, want %v", id, v, name, spent)
			}
		}
	}
}

// history is three orgs' calls: some long before any gateway recorded spend, some
// each month for three years, and some in every hour of the last eight days.
func history(now time.Time) []call {
	calls := []call{{"org-a", time.Date(2019, 5, 1, 0, 0, 0, 0, time.UTC), 3}}
	for i := range 36 {
		calls = append(calls, call{fmt.Sprint("org-", string(rune('a'+i%3))), now.AddDate(0, -i, -9), 0.25})
	}
	for i := range 8 * 24 {
		calls = append(calls, call{fmt.Sprint("org-", string(rune('a'+i%3))), now.Add(-time.Duration(i) * time.Hour), 0.5})
	}
	// On the edge of a day, a month and a year.
	return append(calls, call{"org-b", time.Date(now.Year(), 1, 1, 0, 0, 0, 0, time.UTC), 1},
		call{"org-b", time.Date(now.Year(), now.Month(), 1, 0, 0, 0, 0, time.UTC), 1},
		call{"org-b", now.Truncate(24 * time.Hour), 1})
}

func TestALongPeriodIsReadInPieces(t *testing.T) {
	for _, period := range []string{"daily", "weekly", "monthly", "total"} {
		for _, org := range []string{"", "org-b"} {
			for _, most := range []int{1000, 30, 4} {
				t.Run(fmt.Sprintf("%s %s, %d in one answer", period, org, most), func(t *testing.T) {
					p := newPiecePlane(t, most, history(time.Now().UTC())...)
					slots := make(chan struct{}, 1)
					slots <- struct{}{}
					r := NewSpendReader(p.URL, "", period, org, slots)
					s, err := r.Read(t.Context(), longAgo(time.Hour))
					p.wantSpend(t, s, err, period, org)
					if asked := p.requests(); most == 1000 && (len(asked) != 1 || asked[0] != "- -") {
						t.Errorf("a period that fits one answer was asked for as %v", asked)
					}
					// The reader's own sums are not changed by a read.
					s, err = r.Read(t.Context(), longAgo(time.Hour))
					p.wantSpend(t, s, err, period, org)
				})
			}
		}
	}
}

// A read of many pieces does not keep the others waiting for all of them.
func TestAReadInPiecesLetsTheOthersReadToo(t *testing.T) {
	p := newPiecePlane(t, 30, history(time.Now().UTC())...)
	slots, other := make(chan struct{}, 1), make(chan struct{})
	slots <- struct{}{}
	p.before = func(since, _ string) int {
		if since != "-" && other != nil { // it has begun with the pieces
			go func(done chan struct{}) { slots <- struct{}{}; close(done); <-slots }(other)
			time.Sleep(50 * time.Millisecond)
			other = nil
		}
		return 0
	}
	turn := other
	r := NewSpendReader(p.URL, "", "total", "", slots)
	s, err := r.Read(t.Context(), longAgo(time.Hour))
	p.wantSpend(t, s, err, "total", "")
	select {
	case <-turn:
	default:
		t.Error("the other read has to wait for the end of this one")
	}
	if len(slots) != 1 {
		t.Errorf("%d slots are held after the read, want that of its caller", len(slots))
	}
}

// A read that fails keeps the pieces it has read, and the next one asks only for
// the others.
func TestACutOffReadGoesOnFromTheLastPiece(t *testing.T) {
	p := newPiecePlane(t, 60, history(time.Now().UTC())...)
	r := NewSpendReader(p.URL, "", "total", "", nil)
	first := map[string]bool{}
	p.before = func(_, until string) int {
		if len(first) >= 20 && !first[until] {
			return http.StatusServiceUnavailable
		}
		first[until] = true
		return 0
	}
	if s, err := r.Read(t.Context(), longAgo(time.Hour)); err == nil {
		t.Fatalf("read %v although the control plane went away", s)
	}
	asked := p.requests()
	read := asked[1 : len(asked)-1] // the whole period, and the one that failed
	p.set(func() { p.before = nil })
	s, err := r.Read(t.Context(), longAgo(time.Hour))
	p.wantSpend(t, s, err, "total", "")
	again := p.requests()
	for _, piece := range read {
		if slices.Contains(again, piece) {
			t.Errorf("%s was read again", piece)
		}
	}
	if again[0] != asked[len(asked)-1] {
		t.Errorf("went on with %s, want the piece that failed, %s", again[0], asked[len(asked)-1])
	}
}

// A request that started before recorded's time is in the control plane's log. One
// that started later may come at any time, so its piece is read anew.
func TestWhatIsNotRecordedYetIsReadAgain(t *testing.T) {
	now := time.Now().UTC()
	p := newPiecePlane(t, 20, history(now)...)
	r := NewSpendReader(p.URL, "", "total", "", nil)
	waits := now.Add(-50 * time.Hour)
	recorded := func(context.Context) time.Time { return waits }
	s, err := r.Read(t.Context(), recorded)
	p.wantSpend(t, s, err, "total", "")
	p.requests()

	p.record("org-c", waits, 2)
	p.record("org-new", now, 1)
	s, err = r.Read(t.Context(), recorded)
	p.wantSpend(t, s, err, "total", "")
	if first, want := p.requests()[0], waits.Format("2006-01-02T15"); first[:len(want)] != want {
		t.Errorf("read again from %s, want from the hour of the oldest request that is not recorded, %s", first, want)
	}

	// Without knowing what waits, nothing is kept.
	r = NewSpendReader(p.URL, "", "total", "", nil)
	unknown := func(context.Context) time.Time { return time.Time{} }
	s, err = r.Read(t.Context(), unknown)
	p.wantSpend(t, s, err, "total", "")
	p.record("org-d", now.AddDate(-1, 0, 0), 1)
	s, err = r.Read(t.Context(), unknown)
	p.wantSpend(t, s, err, "total", "")
}

// The pieces of a period that has ended are not added to those of the new one,
// and a piece is never taken for the whole period.
func TestAPeriodThatEndsBetweenTwoPieces(t *testing.T) {
	for period, end := range map[string]time.Time{
		"daily":   time.Date(2026, 3, 18, 0, 0, 0, 0, time.UTC),
		"weekly":  time.Date(2026, 3, 16, 0, 0, 0, 0, time.UTC),
		"monthly": time.Date(2026, 3, 1, 0, 0, 0, 0, time.UTC),
	} {
		for _, org := range []string{"", "org-a"} {
			t.Run(period+" "+org, func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					p := planeInProcess(t, 30)
					start := budget.PeriodStart(period, end.Add(-time.Hour))
					for at := start; at.Before(end); at = at.Add(10 * time.Minute) {
						if period == "daily" || at.Hour() < 3 {
							p.record("org-a", at, 1)
						}
					}
					p.record("org-a", end, 2)
					p.before = func(string, string) int { time.Sleep(time.Second); return 0 }
					time.Sleep(time.Until(end.Add(-4500 * time.Millisecond)))
					r := NewSpendReader(p.URL, "", period, org, nil)
					s, err := r.Read(t.Context(), longAgo(time.Hour))
					if asked := len(p.requests()); time.Now().Before(end) || asked < 5 {
						t.Fatalf("%d requests until %s: the period did not end during the read", asked, time.Now())
					}
					p.wantSpend(t, s, err, period, org)
				})
			})
		}
	}
	t.Run("on the control plane first", func(t *testing.T) {
		now := time.Now().UTC()
		p := newPiecePlane(t, 30, history(now)...)
		r := NewSpendReader(p.URL, "", "weekly", "", nil)
		p.most = 0
		if s, err := r.Read(t.Context(), longAgo(time.Hour)); err == nil {
			t.Fatalf("read %v from pieces that are too long", s)
		}
		p.set(func() { p.most, p.ahead = 30, 8*24*time.Hour })
		if s, err := r.Read(t.Context(), longAgo(time.Hour)); !errors.Is(err, ErrSpendOfAnotherPeriod) {
			t.Fatalf("read %v, %v from a piece of the next week", s, err)
		}
		p.set(func() { p.ahead = 0 })
		s, err := r.Read(t.Context(), longAgo(time.Hour))
		p.wantSpend(t, s, err, "weekly", "")
	})
}

// planeInProcess is a piecePlane without a network: the clock of a synctest bubble
// does not move on while something waits for one.
func planeInProcess(t *testing.T, most int) *piecePlane {
	p := &piecePlane{most: most, Server: &httptest.Server{URL: "http://control-plane.test"}}
	prev := httpClient
	httpClient = &http.Client{Transport: inProcess(p.answer)}
	t.Cleanup(func() { httpClient = prev })
	return p
}

type inProcess http.HandlerFunc

func (h inProcess) RoundTrip(r *http.Request) (*http.Response, error) {
	w := httptest.NewRecorder()
	h(w, r)
	return w.Result(), nil
}

// A limit of the control plane's own can be shorter than the gateway's.
func TestAFailureAfterALongTimeIsAPeriodThatIsTooLong(t *testing.T) {
	prev := SpendSummaryPageTimeout
	SpendSummaryPageTimeout = 3 * time.Second
	t.Cleanup(func() { SpendSummaryPageTimeout = prev })
	for _, status := range []int{500, 502, 503} {
		for _, wait := range []time.Duration{0, 1100 * time.Millisecond} {
			t.Run(fmt.Sprintf("%d after %s", status, wait), func(t *testing.T) {
				p := newPiecePlane(t, 1000, history(time.Now().UTC())...)
				p.before = func(since, until string) int {
					if since == "-" && until == "-" {
						time.Sleep(wait)
						return status
					}
					return 0
				}
				r := NewSpendReader(p.URL, "", "total", "", nil)
				s, err := r.Read(t.Context(), longAgo(time.Hour))
				if wait == 0 {
					if asked := p.requests(); err == nil || len(asked) != 1 {
						t.Errorf("read %v, %v with %d requests; want the failure of the one request", s, err, len(asked))
					}
					return
				}
				p.wantSpend(t, s, err, "total", "")
			})
		}
	}
}

// Only the part of the period that is too long for the usual piece is read in
// shorter ones, and it is not tried in the long one again.
func TestPiecesAreShortOnlyWhereTheyHaveToBe(t *testing.T) {
	now := time.Now().UTC()
	busy := time.Date(now.Year()-1, 3, 1, 0, 0, 0, 0, time.UTC)
	p := newPiecePlane(t, 40)
	for i := range 100 {
		p.record("org-a", busy.Add(time.Duration(i)*7*time.Hour), 1)
	}
	r := NewSpendReader(p.URL, "", "total", "org-a", nil)
	nothing := func(context.Context) time.Time { return time.Time{} }
	s, err := r.Read(t.Context(), nothing)
	p.wantSpend(t, s, err, "total", "org-a")
	first := p.requests()
	months := (now.Year()-2024)*12 + int(now.Month())
	// The whole period, what is before 2024, each month, and the days of March.
	if want := 2 + months + 31; len(first) != want {
		t.Errorf("%d requests, want %d", len(first), want)
	}
	s, err = r.Read(t.Context(), nothing)
	p.wantSpend(t, s, err, "total", "org-a")
	if again := p.requests(); len(again) != len(first)-2 {
		t.Errorf("%d requests the second time, want %d: neither the period nor March as a whole", len(again), len(first)-2)
	}
}

// The next pieces stay short where the ones before them needed the time.
func TestPiecesStayShortWhileTheyTakeLong(t *testing.T) {
	prev := SpendSummaryPageTimeout
	SpendSummaryPageTimeout = time.Second
	t.Cleanup(func() { SpendSummaryPageTimeout = prev })
	day := func(d int) time.Time { return time.Date(2025, 3, d, 0, 0, 0, 0, time.UTC) }
	r := NewSpendReader("", "", "total", "", nil)
	r.tooLong = []stretch{{size: aMonth, start: day(1), end: day(32)}}
	for d := 1; d <= 31; d++ {
		if r.size(day(d)) != aDay {
			t.Fatalf("March %d is read as a piece of size %d, want a day", d, r.size(day(d)))
		}
		r.passed(day(d), day(d+1), 50*time.Millisecond)
	}
	if r.size(day(32)) != aDay {
		t.Error("April is read as a month, although the days of March took 1.5 times what one piece may")
	}
	for d := 32; d <= 61; d++ {
		r.passed(day(d), day(d+1), time.Millisecond)
	}
	if r.size(day(62)) != aMonth {
		t.Error("May is read by day, although all of April took 30 ms")
	}
}

// An hour that is too long, or a control plane that is away, is an error, and the
// next Read tries again.
func TestAPieceThatCannotBeReadIsAnError(t *testing.T) {
	now := time.Now().UTC()
	p := newPiecePlane(t, 5)
	p.record("org-a", now.Truncate(time.Hour), 6)
	r := NewSpendReader(p.URL, "", "daily", "", nil)
	for range 3 {
		if s, err := r.Read(t.Context(), longAgo(time.Hour)); err == nil {
			t.Fatalf("read %v from an hour that is too long", s)
		}
	}
	p.set(func() { p.most = 6 })
	s, err := r.Read(t.Context(), longAgo(time.Hour))
	p.wantSpend(t, s, err, "daily", "")
}

// A control plane that predates since and until refuses them, or answers for the
// whole period. Its answers are never added up.
func TestAControlPlaneThatKnowsNoPieces(t *testing.T) {
	for name, change := range map[string]func(*piecePlane){
		"refuses them": func(p *piecePlane) {
			p.before = func(since, until string) int {
				if since != "-" || until != "-" {
					return http.StatusBadRequest
				}
				return 0
			}
		},
		"ignores them": func(p *piecePlane) {
			p.whole = true
			p.before = func(since, until string) int {
				if since == "-" && until == "-" && p.most < 1000 {
					return http.StatusGatewayTimeout
				}
				return 0
			}
			p.most = 999
		},
	} {
		for _, org := range []string{"", "org-a"} {
			t.Run(name+" "+org, func(t *testing.T) {
				p := newPiecePlane(t, 10, history(time.Now().UTC())...)
				change(p)
				r := NewSpendReader(p.URL, "", "total", org, nil)
				for range 2 {
					s, err := r.Read(t.Context(), longAgo(time.Hour))
					if err == nil || refusedQuery(err) || !isTooLong(t.Context(), err) {
						t.Fatalf("read %v, error %v; want the timeout of the whole period", s, err)
					}
					if asked := p.requests(); len(asked) != 2 || asked[0] != "- -" {
						t.Errorf("asked for %v, want the whole period and one piece", asked)
					}
				}
				if _, unpaged := spendSummaryUnpaged.Load(p.URL); unpaged {
					t.Error("the control plane counts as one that does not page")
				}
				p.set(func() { p.most = 1000 })
				s, err := r.Read(t.Context(), longAgo(time.Hour))
				p.wantSpend(t, s, err, "total", org)
			})
		}
	}
}

// A request that gets no answer in its time is one that asked for too much. The
// end of the read's own time is not.
func TestAnAnswerThatDoesNotCome(t *testing.T) {
	prev := SpendSummaryPageTimeout
	SpendSummaryPageTimeout = 300 * time.Millisecond
	t.Cleanup(func() { SpendSummaryPageTimeout = prev })
	closed := make(chan struct{})
	var mu sync.Mutex
	var asked []url.Values
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		mu.Lock()
		asked = append(asked, q)
		mu.Unlock()
		if !q.Has("since") && !q.Has("until") {
			select {
			case <-r.Context().Done():
			case <-closed:
			}
			return
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":"daily","period_start":%q,"orgs":{"org-a":{"total_spend":1}}`, budget.PeriodStart("daily", time.Now().UTC()).Format(time.RFC3339))
		for _, name := range []string{"since", "until"} {
			if q.Has(name) {
				fmt.Fprintf(w, `,%q:%q`, name, q.Get(name))
			}
		}
		fmt.Fprint(w, `}}`)
	}))
	t.Cleanup(func() { close(closed); srv.Close() })

	ctx, cancel := context.WithTimeout(t.Context(), 100*time.Millisecond)
	defer cancel()
	r := NewSpendReader(srv.URL, "", "daily", "", nil)
	if _, err := r.Read(ctx, longAgo(time.Hour)); err == nil || r.inPieces {
		t.Errorf("err = %v, in pieces %v; want an error, and the whole period once more", err, r.inPieces)
	}
	if time.Now().UTC().Hour() == 0 {
		t.Skip("the first hour of a day is one piece, as the day is")
	}
	s, err := r.Read(t.Context(), longAgo(time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if hours := len(asked) - 2; s.Orgs["org-a"].TotalSpend != float64(hours) || hours < 2 {
		t.Errorf("%d hours that cost 1 each add up to %v", hours, s.Orgs["org-a"].TotalSpend)
	}
}
