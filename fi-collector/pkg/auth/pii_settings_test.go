package auth

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const (
	piiKey      = "ck-pii"
	piiVisibleA = "p-visible-a"
	piiVisibleB = "bbbbbbbb-0000-4000-8000-000000000002"
	piiHidden   = "p-hidden"
)

// piiClock is a settable clock, safe for concurrent use.
type piiClock struct {
	mu  sync.Mutex
	now time.Time
}

func newPIIClock() *piiClock {
	return &piiClock{now: time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)}
}

func (c *piiClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *piiClock) Advance(d time.Duration) {
	c.mu.Lock()
	c.now = c.now.Add(d)
	c.mu.Unlock()
}

type piiAnswerFunc func(ids []string) (map[string]PIIRead, error)

// piiAnswer answers every id with value.
func piiAnswer(value func(id string) (PIIRead, error)) piiAnswerFunc {
	return func(ids []string) (map[string]PIIRead, error) {
		out := make(map[string]PIIRead, len(ids))
		for _, id := range ids {
			read, err := value(id)
			if err != nil {
				return nil, err
			}
			out[id] = read
		}
		return out, nil
	}
}

func piiOn(string) (PIIRead, error) { return PIIRead{Enabled: true, Known: true}, nil }

// fakePIIReader answers synchronous reads with answer and background reads
// with refresh (answer when nil), and counts them.
type fakePIIReader struct {
	mu         sync.Mutex
	answer     piiAnswerFunc
	refresh    piiAnswerFunc
	gate       chan struct{} // non-nil: synchronous reads wait for it to close
	started    chan struct{} // non-nil: told, without blocking, when a synchronous read begins
	reads      map[string]int
	statements int
	refreshes  int
}

func (r *fakePIIReader) ReadProjectPIIRedaction(ctx context.Context, ids []string) (map[string]PIIRead, error) {
	r.mu.Lock()
	r.statements++
	if r.reads == nil {
		r.reads = make(map[string]int)
	}
	for _, id := range ids {
		r.reads[id]++
	}
	answer, gate, started := r.answer, r.gate, r.started
	r.mu.Unlock()
	if started != nil {
		select {
		case started <- struct{}{}:
		default:
		}
	}
	if gate != nil {
		select {
		case <-gate:
		case <-ctx.Done():
		}
		// Even if both channels are ready, a canceled query cannot succeed.
		if err := ctx.Err(); err != nil {
			return nil, err
		}
	}
	return answer(ids)
}

func (r *fakePIIReader) ReadProjectPIIRedactionIfIdle(_ context.Context, ids []string) (map[string]PIIRead, error) {
	r.mu.Lock()
	r.refreshes++
	refresh := r.refresh
	if refresh == nil {
		refresh = r.answer
	}
	r.mu.Unlock()
	return refresh(ids)
}

func (r *fakePIIReader) setAnswer(answer piiAnswerFunc) {
	r.mu.Lock()
	r.answer = answer
	r.mu.Unlock()
}

func (r *fakePIIReader) counts() (reads map[string]int, statements, refreshes int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	reads = make(map[string]int, len(r.reads))
	for id, n := range r.reads {
		reads[id] = n
	}
	return reads, r.statements, r.refreshes
}

// newPIIAuth is an Authenticator on clock and reader (none when nil) whose
// cache holds, under piiKey, a result mapping two visible projects and one
// hidden project.
func newPIIAuth(clock *piiClock, reader *fakePIIReader, maxAge time.Duration) (*Authenticator, *ResolveResult) {
	a := &Authenticator{
		cache: newCache(5*time.Minute, time.Hour),
		log:   slog.New(slog.NewTextHandler(io.Discard, nil)),
		clock: clock.Now,
	}
	a.cfg.PIIMaxAge = maxAge
	if reader != nil {
		a.piiReader = reader
	}
	result := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t", Projects: map[string]string{
		"visible-a": piiVisibleA, "visible-b": piiVisibleB, routeHiddenKey: piiHidden,
	}}
	a.cache.putPositive(piiKey, result)
	return a, result
}

func TestPIIMaxAgeDefaultsAndClamp(t *testing.T) {
	for _, c := range []struct {
		name string
		cfg  Config
		want time.Duration
	}{
		{"unset", Config{}, 30 * time.Second},
		{"kept", Config{PIIMaxAge: 10 * time.Second}, 10 * time.Second},
		{"above cache_ttl", Config{PIIMaxAge: time.Hour}, 5 * time.Minute},
		{"below the floor", Config{PIIMaxAge: 10 * time.Millisecond}, time.Second},
		{"cache_ttl below the floor", Config{CacheTTL: 20 * time.Millisecond}, time.Second},
	} {
		cfg := c.cfg
		cfg.defaults()
		if cfg.PIIMaxAge != c.want {
			t.Errorf("%s: PIIMaxAge = %v, want %v", c.name, cfg.PIIMaxAge, c.want)
		}
	}
}

// A reading is fresh only while less than the max age has passed since its
// read began: at exactly the max age it is stale, and it is read again.
func TestPIIReadingIsFreshOnlyWithinMaxAge(t *testing.T) {
	const maxAge = 30 * time.Second
	t0 := newPIIClock().Now()
	s := piiSetting{enabled: true, known: true, readAt: t0}
	for _, c := range []struct {
		at   time.Duration
		want PIIState
	}{
		{0, PIIFresh},
		{maxAge - time.Nanosecond, PIIFresh},
		{maxAge, PIIStale},
		{maxAge + time.Nanosecond, PIIStale},
	} {
		got := s.reading(t0.Add(c.at), maxAge)
		if got.State != c.want || !got.Enabled || got.Age != c.at {
			t.Errorf("at %v: reading = %+v, want %v", c.at, got, c.want)
		}
		if s.needsRead(t0.Add(c.at), maxAge) != (c.want != PIIFresh) {
			t.Errorf("at %v: needsRead disagrees with state %v", c.at, c.want)
		}
	}

	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(piiOn)}
	a, result := newPIIAuth(clock, reader, maxAge)
	ctx := context.Background()
	read := func() PIIReading {
		t.Helper()
		return a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA})[piiVisibleA]
	}
	if got := read(); got.State != PIIFresh || !got.Enabled || got.Age != 0 {
		t.Fatalf("first reading = %+v", got)
	}
	clock.Advance(maxAge - time.Nanosecond)
	if got := read(); got.State != PIIFresh || got.Age != maxAge-time.Nanosecond {
		t.Fatalf("reading just inside the max age = %+v", got)
	}
	if reads, _, _ := reader.counts(); reads[piiVisibleA] != 1 {
		t.Fatalf("%d reads inside the max age, want 1", reads[piiVisibleA])
	}
	clock.Advance(time.Nanosecond)
	if got := read(); got.State != PIIFresh || got.Age != 0 {
		t.Fatalf("reading at the max age = %+v, want a new read", got)
	}
	if reads, _, _ := reader.counts(); reads[piiVisibleA] != 2 {
		t.Fatalf("%d reads, want a second one at the max age", reads[piiVisibleA])
	}
}

// A read that began earlier never replaces one that began later, whatever
// order they finish in.
func TestPIIOlderReadNeverOverwritesNewer(t *testing.T) {
	var s piiStore
	t1 := newPIIClock().Now()
	t2 := t1.Add(time.Second)
	if !s.put("p", PIIRead{Enabled: true, Known: true}, t2) {
		t.Fatal("the first read was not kept")
	}
	if s.put("p", PIIRead{Known: true}, t1) {
		t.Fatal("an older read replaced a newer one")
	}
	if s.put("p", PIIRead{Known: true}, t2) {
		t.Fatal("a read that began at the same instant replaced the stored one")
	}
	if got := s.get("p"); !got.enabled || !got.known || !got.readAt.Equal(t2) {
		t.Fatalf("stored = %+v", got)
	}
	if !s.put("p", PIIRead{Known: true}, t2.Add(time.Nanosecond)) || s.get("p").enabled {
		t.Fatal("a newer read was not kept")
	}

	// A synchronous read that began before a refresh and finishes after it
	// with the old value is dropped.
	clock := newPIIClock()
	gate := make(chan struct{})
	started := make(chan struct{}, 1)
	reader := &fakePIIReader{
		answer:  piiAnswer(func(string) (PIIRead, error) { return PIIRead{Known: true}, nil }),
		refresh: piiAnswer(piiOn),
		gate:    gate,
		started: started,
	}
	a, result := newPIIAuth(clock, reader, 30*time.Second)
	ctx := context.Background()
	done := make(chan PIIReading, 1)
	go func() {
		done <- a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA})[piiVisibleA]
	}()
	<-started
	clock.Advance(time.Second)
	refreshedAt := clock.Now()
	a.refreshPIISettings(ctx)
	// The synchronous read ends later still; it is stored under the time it
	// began, so it does not replace the refresh.
	clock.Advance(time.Second)
	close(gate)
	if got := <-done; got.State != PIIFresh || !got.Enabled || got.Age != time.Second {
		t.Fatalf("reading = %+v, want the refresh's newer true", got)
	}
	if got := a.pii.get(piiVisibleA); !got.enabled || !got.readAt.Equal(refreshedAt) {
		t.Fatalf("stored = %+v, want the refresh's read at %v", got, refreshedAt)
	}
}

// A reading is stored under the time its read began, not the time it ended,
// on the synchronous path and on the refresh path alike.
func TestPIIReadIsStampedWhenItBegins(t *testing.T) {
	const maxAge = 30 * time.Second
	const latency = 2 * time.Second
	clock := newPIIClock()
	slow := piiAnswer(func(string) (PIIRead, error) {
		clock.Advance(latency)
		return PIIRead{Known: true}, nil
	})
	reader := &fakePIIReader{answer: slow, refresh: slow}
	a, result := newPIIAuth(clock, reader, maxAge)
	ctx := context.Background()

	began := clock.Now()
	if r := a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA})[piiVisibleA]; r.State != PIIFresh || r.Age != latency {
		t.Fatalf("synchronous reading = %+v, want fresh with age %v", r, latency)
	}
	if got := a.pii.get(piiVisibleA); !got.readAt.Equal(began) {
		t.Fatalf("synchronous read stored at %v, want %v when it began", got.readAt, began)
	}

	clock.Advance(time.Second)
	began = clock.Now()
	a.refreshPIISettings(ctx)
	if got := a.pii.get(piiVisibleA); !got.readAt.Equal(began) {
		t.Fatalf("refresh stored at %v, want %v when it began", got.readAt, began)
	}
}

// Freshness is judged when the call answers. An id that was fresh when the
// call began, and aged out while another id of the same call was read, is not
// returned fresh.
func TestPIIFreshnessIsJudgedWhenTheCallAnswers(t *testing.T) {
	const maxAge = 30 * time.Second
	const latency = 2 * time.Second
	clock := newPIIClock()
	off := piiAnswer(func(string) (PIIRead, error) { return PIIRead{Known: true}, nil })
	reader := &fakePIIReader{answer: off}
	a, result := newPIIAuth(clock, reader, maxAge)
	ctx := context.Background()

	if r := a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA})[piiVisibleA]; r.State != PIIFresh || r.Enabled {
		t.Fatalf("first reading = %+v", r)
	}
	// Just inside the max age, a call also asks for an id never read, whose
	// read takes latency.
	clock.Advance(maxAge - time.Millisecond)
	reader.setAnswer(func(ids []string) (map[string]PIIRead, error) {
		clock.Advance(latency)
		return off(ids)
	})
	got := a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA, piiVisibleB})
	if r := got[piiVisibleA]; r.State != PIIStale || r.Enabled || r.Age != maxAge-time.Millisecond+latency {
		t.Fatalf("aged-out id = %+v, want stale with the age at the answer", r)
	}
	if r := got[piiVisibleB]; r.State != PIIFresh || r.Age != latency {
		t.Fatalf("id read in the call = %+v", r)
	}
	if reads, _, _ := reader.counts(); reads[piiVisibleA] != 1 || reads[piiVisibleB] != 1 {
		t.Fatalf("reads = %v, want one of each", reads)
	}
}

// A project that was never read, whose row is gone, or whose read failed is
// never fresh.
func TestPIIUnknownAndFailedReadsAreNotFresh(t *testing.T) {
	const maxAge = 30 * time.Second
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(func(id string) (PIIRead, error) {
		if id == piiVisibleB {
			return PIIRead{}, nil // deleted or missing
		}
		return PIIRead{Enabled: true, Known: true}, nil
	})}
	a, result := newPIIAuth(clock, reader, maxAge)
	ctx := context.Background()
	ids := []string{piiVisibleA, piiVisibleB}

	got := a.ProjectPIIRedactions(ctx, piiKey, result, ids)
	if r := got[piiVisibleA]; r.State != PIIFresh || !r.Enabled {
		t.Fatalf("known project = %+v", r)
	}
	if r := got[piiVisibleB]; r.State != PIINeverRead || !r.Deleted || r.Enabled {
		t.Fatalf("deleted project = %+v, want never read", r)
	}
	// A recent unknown answer is not read again before it ages out.
	clock.Advance(maxAge - time.Nanosecond)
	if r := a.ProjectPIIRedactions(ctx, piiKey, result, ids)[piiVisibleB]; r.State != PIINeverRead {
		t.Fatalf("deleted project later = %+v", r)
	}
	if reads, _, _ := reader.counts(); reads[piiVisibleB] != 1 {
		t.Fatalf("deleted project read %d times, want 1", reads[piiVisibleB])
	}

	// Every read fails from here on.
	reader.setAnswer(func([]string) (map[string]PIIRead, error) { return nil, errors.New("connection refused") })
	clock.Advance(time.Nanosecond)
	got = a.ProjectPIIRedactions(ctx, piiKey, result, ids)
	if r := got[piiVisibleA]; r.State != PIIRefreshFailed || !r.Enabled || r.Age != maxAge {
		t.Fatalf("known project after a failed read = %+v, want refresh_failed with the last successful reading's age", r)
	}
	if r := got[piiVisibleB]; r.State != PIINeverRead || !r.Deleted || r.Enabled {
		t.Fatalf("deleted project after a failed read = %+v", r)
	}
	// Reads keep failing: the known setting stays stale and ages.
	clock.Advance(5 * time.Minute)
	got = a.ProjectPIIRedactions(ctx, piiKey, result, ids)
	if r := got[piiVisibleA]; r.State != PIIRefreshFailed || !r.Enabled || r.Age != maxAge+5*time.Minute {
		t.Fatalf("known project after more failed reads = %+v", r)
	}
	if r := got[piiVisibleB]; r.State != PIINeverRead || !r.Deleted || r.Enabled {
		t.Fatalf("deleted project after more failed reads = %+v", r)
	}

	// No reader at all: never read, and the read this call needed failed.
	b, bResult := newPIIAuth(clock, nil, maxAge)
	if r := b.ProjectPIIRedactions(ctx, piiKey, bResult, ids)[piiVisibleA]; r.State != PIINeverRead || r.Deleted || r.Enabled || r.Age != 0 {
		t.Fatalf("without a reader = %+v", r)
	}

	// The caller stops waiting while its read is in flight.
	gate := make(chan struct{})
	t.Cleanup(func() { close(gate) })
	slow := &fakePIIReader{answer: piiAnswer(piiOn), gate: gate}
	c, cResult := newPIIAuth(clock, slow, maxAge)
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if r := c.ProjectPIIRedactions(canceled, piiKey, cResult, ids)[piiVisibleA]; r.State != PIINeverRead || r.Deleted {
		t.Fatalf("caller gone = %+v", r)
	}
}

// An id outside the caller's live result and workspace is out of scope and
// costs no read.
func TestPIIScopeIsTheCallersResult(t *testing.T) {
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(piiOn)}
	a, result := newPIIAuth(clock, reader, 30*time.Second)
	ctx := context.Background()

	got := a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA, piiHidden, "p-unmapped", ""})
	for _, id := range []string{piiVisibleA, piiHidden} {
		if r := got[id]; r.State != PIIFresh || !r.Enabled {
			t.Errorf("%s = %+v, want fresh", id, r)
		}
	}
	for _, id := range []string{"p-unmapped", ""} {
		if r := got[id]; r.State != PIIOutOfScope {
			t.Errorf("%q = %+v, want out of scope", id, r)
		}
	}

	// A result that is not the live cache entry of its key is out of scope
	// on purpose: a request holding a revoked, expired or replaced result
	// restarts authentication.
	other := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t", Projects: map[string]string{"visible-b": piiVisibleB}}
	if r := a.ProjectPIIRedactions(ctx, "another-key", other, []string{piiVisibleB})[piiVisibleB]; r.State != PIIOutOfScope {
		t.Errorf("uncached result = %+v", r)
	}
	a.cache.putPositive(piiKey, other)
	if r := a.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA})[piiVisibleA]; r.State != PIIOutOfScope {
		t.Errorf("replaced result = %+v", r)
	}
	var none *Authenticator
	if r := none.ProjectPIIRedactions(ctx, piiKey, result, []string{piiVisibleA})[piiVisibleA]; r.State != PIIOutOfScope {
		t.Errorf("nil authenticator = %+v", r)
	}

	reads, _, _ := reader.counts()
	if len(reads) != 2 || reads[piiVisibleA] != 1 || reads[piiHidden] != 1 {
		t.Fatalf("reads = %v, want one of each in-scope id only", reads)
	}
}

func TestPIIFailedRefreshDoesNotRenewOffReading(t *testing.T) {
	const maxAge = 30 * time.Second
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(func(string) (PIIRead, error) { return PIIRead{Known: true}, nil })}
	a, result := newPIIAuth(clock, reader, maxAge)
	a.cfg.CacheTTL = time.Minute
	read := func(ids ...string) PIIReading {
		return a.ProjectPIIRedactions(t.Context(), piiKey, result, ids)[piiVisibleA]
	}
	if r := read(piiVisibleA); r.State != PIIFresh || r.Enabled {
		t.Fatal("missing initial off reading")
	}
	clock.Advance(maxAge - time.Second)
	reader.refresh = func([]string) (map[string]PIIRead, error) { return nil, errPIIPoolBusy }
	a.refreshPIISettings(t.Context())
	reader.setAnswer(func([]string) (map[string]PIIRead, error) {
		clock.Advance(time.Second)
		return nil, errors.New("read unavailable")
	})
	// A is still inside maxAge on entry and ages out while B reads. Its
	// failed refresh must not be classified as a no-failure race.
	if r := read(piiVisibleA, piiVisibleB); r.State != PIIRefreshFailed || r.Enabled || r.Age != maxAge {
		t.Fatalf("after background failure = %+v", r)
	}
	clock.Advance(a.cfg.CacheTTL - maxAge)
	if r := read(piiVisibleA); r.State != PIIRefreshFailed || r.Enabled || r.Age <= a.cfg.CacheTTL {
		t.Fatalf("repeated failure restarted the off grace: %+v", r)
	}
}

func TestPIIOnlyConfirmedAbsenceCountsAsDeleted(t *testing.T) {
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(func(string) (PIIRead, error) { return PIIRead{}, nil })}
	a, result := newPIIAuth(clock, reader, defaultPIIMaxAge)
	got := a.ProjectPIIRedactions(t.Context(), piiKey, result, []string{piiVisibleA, piiVisibleB})
	if r := got[piiVisibleA]; r.State != PIINeverRead || r.Deleted {
		t.Fatal("an id not sent to the primary was treated as a permanent drop")
	}
	if r := got[piiVisibleB]; r.State != PIINeverRead || !r.Deleted {
		t.Fatal("a confirmed absent id was not marked deleted")
	}
}

func TestPIIIncompleteRefreshKeepsLastSuccess(t *testing.T) {
	const ttl = minPIIMaxAge / 2
	for _, enabled := range []bool{false, true} {
		clock := newPIIClock()
		reader := &fakePIIReader{answer: piiAnswer(func(string) (PIIRead, error) {
			return PIIRead{Known: true, Enabled: enabled}, nil
		})}
		a, result := newPIIAuth(clock, reader, minPIIMaxAge)
		a.cfg.CacheTTL = ttl
		read := func() PIIReading {
			return a.ProjectPIIRedactions(t.Context(), piiKey, result, []string{piiVisibleA})[piiVisibleA]
		}
		if r := read(); r.State != PIIFresh || r.Enabled != enabled {
			t.Fatalf("initial reading = %+v", r)
		}
		clock.Advance(ttl)
		reader.refresh = func([]string) (map[string]PIIRead, error) { return nil, nil }
		a.refreshPIISettings(t.Context())
		clock.Advance(time.Nanosecond)
		if r := read(); r.State != PIIRefreshFailed || r.Enabled != enabled || r.Age != ttl+time.Nanosecond {
			t.Fatalf("incomplete refresh inside max age = %+v", r)
		}
		reader.refresh = nil
		a.refreshPIISettings(t.Context())
		if r := read(); r.State != PIIFresh || r.Enabled != enabled || r.Age != 0 {
			t.Fatalf("successful refresh did not restore freshness: %+v", r)
		}
	}
}

func TestPIIReadRechecksGenerationAfterWaiting(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(*Authenticator, *ResolveResult)
		other  PIIState
	}{
		{"new result", func(a *Authenticator, r *ResolveResult) {
			a.cache.putPositive(piiKey, &ResolveResult{OrgID: r.OrgID, WorkspaceID: r.WorkspaceID})
		}, PIIOutOfScope},
		{"new entry for same result", func(a *Authenticator, r *ResolveResult) {
			a.cache.putPositive(piiKey, r)
		}, PIIOutOfScope},
		{"project removed in place", func(a *Authenticator, _ *ResolveResult) {
			a.cache.evictProjectID(piiVisibleA)
		}, PIIFresh},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gate := make(chan struct{})
			started := make(chan struct{}, 1)
			reader := &fakePIIReader{answer: piiAnswer(piiOn), gate: gate, started: started}
			a, result := newPIIAuth(newPIIClock(), reader, defaultPIIMaxAge)
			done := make(chan map[string]PIIReading, 1)
			go func() {
				done <- a.ProjectPIIRedactions(t.Context(), piiKey, result, []string{piiVisibleA, piiVisibleB})
			}()
			select {
			case <-started:
			case <-time.After(piiReadTimeout):
				close(gate)
				t.Fatal("settings read did not start")
			}
			tc.change(a, result)
			close(gate)
			got := <-done
			if r := got[piiVisibleA]; r.State != PIIOutOfScope || r.Enabled {
				t.Fatalf("invalidated project after read = %+v", r)
			}
			if r := got[piiVisibleB]; r.State != tc.other || r.Enabled != (tc.other == PIIFresh) {
				t.Fatalf("other project after read = %+v", r)
			}
		})
	}
}

type piiDeadlineReader struct {
	*fakePIIReader
	timeout chan time.Duration
}

func (r *piiDeadlineReader) ReadProjectPIIRedaction(ctx context.Context, _ []string) (map[string]PIIRead, error) {
	deadline, ok := ctx.Deadline()
	if !ok {
		r.timeout <- -1
		return nil, errors.New("missing read deadline")
	}
	r.timeout <- time.Until(deadline)
	<-ctx.Done()
	return nil, ctx.Err()
}

func TestPIISharedReadHasOwnTimeout(t *testing.T) {
	a, result := newPIIAuth(newPIIClock(), nil, defaultPIIMaxAge)
	r := &piiDeadlineReader{timeout: make(chan time.Duration, 1)}
	a.piiReader = r
	reading := a.ProjectPIIRedactions(t.Context(), piiKey, result, []string{piiVisibleA})[piiVisibleA]
	if d := <-r.timeout; d < 0 || d > piiReadTimeout {
		t.Fatalf("shared read timeout = %v", d)
	}
	if reading.State != PIINeverRead || reading.Deleted {
		t.Fatalf("timed-out first read = %+v", reading)
	}
}

func TestPIISharedReadSurvivesCallerCancellation(t *testing.T) {
	gate := make(chan struct{})
	release := sync.OnceFunc(func() { close(gate) })
	defer release()
	started := make(chan struct{}, 1)
	reader := &fakePIIReader{answer: piiAnswer(piiOn), started: started, gate: gate}
	a, result := newPIIAuth(newPIIClock(), reader, defaultPIIMaxAge)
	read := func(ctx context.Context, ids ...string) <-chan map[string]PIIReading {
		done := make(chan map[string]PIIReading, 1)
		go func() { done <- a.ProjectPIIRedactions(ctx, piiKey, result, ids) }()
		return done
	}
	waitForRead := func() {
		t.Helper()
		select {
		case <-started:
		case <-time.After(piiReadTimeout):
			t.Fatal("primary read did not start")
		}
	}

	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	owner := read(ctx, piiVisibleA)
	waitForRead()
	// Starting the read of B proves this caller has claimed its whole set:
	// it is already sharing the pending read of A when the owner leaves.
	waiter := read(t.Context(), piiVisibleA, piiVisibleB)
	waitForRead()
	cancel()
	select {
	case got := <-owner:
		if got[piiVisibleA].State != PIINeverRead {
			t.Fatal("canceled caller saw a reading before the primary answered")
		}
	case <-time.After(piiReadTimeout):
		t.Fatal("canceled caller did not stop waiting")
	}
	release()
	got := <-waiter
	reads, _, _ := reader.counts()
	for _, id := range []string{piiVisibleA, piiVisibleB} {
		if r := got[id]; r.State != PIIFresh || !r.Enabled || reads[id] != 1 {
			t.Errorf("waiter: %s state = %v, enabled = %t, primary reads = %d", id, r.State, r.Enabled, reads[id])
		}
	}
}

func TestPIIHiddenSettingWithoutSourceColumns(t *testing.T) {
	for _, enabled := range []bool{false, true} {
		if r := piiRowSetting(false, true, enabled, false); !r.Known || !r.Enabled || !r.Hidden {
			t.Fatal("hidden project without source links did not redact")
		}
		if r := piiRowSetting(true, true, enabled, false); r != (PIIRead{}) {
			t.Fatal("deleted hidden project has a live reading")
		}
		if r := piiRowSetting(false, true, enabled, true); !r.Known || r.Enabled != enabled {
			t.Fatal("hidden project with source columns did not use its effective setting")
		}
	}
}

// Many concurrent callers asking for overlapping ids cause one synchronous
// read per id.
func TestPIIOneSynchronousReadPerIDUnderConcurrentCallers(t *testing.T) {
	clock := newPIIClock()
	gate := make(chan struct{})
	started := make(chan struct{}, 1)
	reader := &fakePIIReader{answer: piiAnswer(piiOn), gate: gate, started: started}
	a, result := newPIIAuth(clock, reader, 30*time.Second)
	sets := [][]string{
		{piiVisibleA, piiVisibleB},
		{piiVisibleB, piiHidden},
		{piiHidden, piiVisibleA, piiVisibleA},
	}
	const callers = 60
	results := make([]map[string]PIIReading, callers)
	var wg sync.WaitGroup
	for i := range callers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			results[i] = a.ProjectPIIRedactions(context.Background(), piiKey, result, sets[i%len(sets)])
		}()
	}
	<-started
	// Let the other callers reach the read in flight before it ends; the
	// count below holds whenever they arrive.
	time.Sleep(20 * time.Millisecond)
	close(gate)
	wg.Wait()

	reads, _, _ := reader.counts()
	for _, id := range []string{piiVisibleA, piiVisibleB, piiHidden} {
		if reads[id] != 1 {
			t.Errorf("%s read %d times, want 1", id, reads[id])
		}
	}
	for i, got := range results {
		for id, r := range got {
			if r.State != PIIFresh || !r.Enabled {
				t.Fatalf("caller %d: %s = %+v", i, id, r)
			}
		}
	}
}

// The bound: the flag turns on at tc. Whatever happens to the refresh, no
// decision at or after tc + PIIMaxAge is a fresh off; every one is either on
// or not fresh, and a stale reading carries its age for the caller's own
// limit. A read that begins shortly before tc
// answers off and ends only after tc, so a reading stamped when its read ended
// rather than when it began would break the bound.
func TestPIIBoundAfterTheFlagTurnsOn(t *testing.T) {
	const maxAge = 3 * time.Second
	const step = 250 * time.Millisecond
	// How long a read that is in flight at tc takes; under maxAge.
	const latency = 2500 * time.Millisecond
	for _, sched := range []struct {
		name       string
		tick       bool // the refresh loop runs every maxAge/2
		busy       bool // the refresh never finds a free connection
		failFromTC bool // every read fails from tc on
	}{
		{name: "refresh succeeds", tick: true},
		{name: "reads fail from tc", tick: true, failFromTC: true},
		{name: "pool busy, ticks skip", tick: true, busy: true},
		{name: "no refresh loop", tick: false},
	} {
		t.Run(sched.name, func(t *testing.T) {
			clock := newPIIClock()
			start := clock.Now()
			// Off the step grid, so reads land on both sides of it.
			tc := start.Add(7*time.Second + 100*time.Millisecond)
			// Reads that were in flight at tc. Synchronous reads run in
			// another goroutine.
			var straddled atomic.Int32
			value := func(ids []string) (map[string]PIIRead, error) {
				// The answer is that of the statement's snapshot, taken as
				// the read begins.
				snapshot := clock.Now()
				if snapshot.Before(tc) && !snapshot.Add(latency).Before(tc) {
					straddled.Add(1)
					clock.Advance(latency)
				}
				if sched.failFromTC && !snapshot.Before(tc) {
					return nil, errors.New("connection refused")
				}
				out := make(map[string]PIIRead, len(ids))
				for _, id := range ids {
					out[id] = PIIRead{Enabled: !snapshot.Before(tc), Known: true}
				}
				return out, nil
			}
			reader := &fakePIIReader{answer: value, refresh: value}
			if sched.busy {
				reader.refresh = func([]string) (map[string]PIIRead, error) { return nil, errPIIPoolBusy }
			}
			a, result := newPIIAuth(clock, reader, maxAge)
			ctx := context.Background()
			ids := []string{piiVisibleA, piiHidden}

			// Time only moves forward: by step between decisions, and by
			// latency inside a read in flight at tc. Each decision is judged
			// at the time it was answered.
			var offBefore, after, onAfter int
			nextTick := start
			for end := tc.Add(4 * maxAge); !clock.Now().After(end); clock.Advance(step) {
				if now := clock.Now(); sched.tick && !now.Before(nextTick) {
					nextTick = now.Add(maxAge / 2)
					a.refreshPIISettings(ctx)
				}
				readings := a.ProjectPIIRedactions(ctx, piiKey, result, ids)
				answered := clock.Now()
				for id, r := range readings {
					switch {
					case answered.Before(tc):
						if r.State == PIIFresh && !r.Enabled {
							offBefore++
						}
					case !answered.Before(tc.Add(maxAge)):
						after++
						if r.State == PIIFresh && !r.Enabled {
							t.Fatalf("%s at tc+%v: %+v is a fresh off after the bound", id, answered.Sub(tc), r)
						}
						if r.State == PIIFresh {
							onAfter++
						}
					}
				}
			}
			if offBefore == 0 || after == 0 || straddled.Load() == 0 {
				t.Fatalf("decisions: %d fresh off before tc, %d after the bound, %d reads in flight at tc; the schedule proves nothing",
					offBefore, after, straddled.Load())
			}
			if sched.failFromTC && onAfter != 0 {
				t.Fatalf("%d fresh readings after the bound although every read failed", onAfter)
			}
			if !sched.failFromTC && onAfter == 0 {
				t.Fatal("the flag was never read on after the bound")
			}
			_, statements, refreshes := reader.counts()
			if sched.tick && refreshes == 0 {
				t.Fatal("the refresh never ran")
			}
			if sched.busy && statements == 0 {
				t.Fatal("with the refresh skipped, no synchronous read was made")
			}
		})
	}
}

func TestPIIIdleOptInSurvivesFailedRead(t *testing.T) {
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(piiOn)}
	a, result := newPIIAuth(clock, reader, defaultPIIMaxAge)
	read := func() PIIReading {
		return a.ProjectPIIRedactions(t.Context(), piiKey, result, []string{piiVisibleB})[piiVisibleB]
	}
	if r := read(); r.State != PIIFresh || !r.Enabled {
		t.Fatal("expected an initial opt-in")
	}
	const idle = piiActiveWindow + time.Second
	clock.Advance(idle)
	a.refreshPIISettings(t.Context())
	if _, _, refreshes := reader.counts(); refreshes != 0 {
		t.Fatal("idle opt-in triggered a background read")
	}
	reader.setAnswer(func([]string) (map[string]PIIRead, error) { return nil, errors.New("unavailable") })
	if r := read(); r.State != PIIRefreshFailed || !r.Enabled || r.Age != idle {
		t.Fatal("failed read did not retain the idle opt-in and its original age")
	}
	reader.setAnswer(piiAnswer(func(string) (PIIRead, error) { return PIIRead{Known: true}, nil }))
	clock.Advance(time.Second)
	a.refreshPIISettings(t.Context())
	if r := read(); r.State != PIIFresh || r.Enabled {
		t.Fatal("reactivated project did not pick up the newer off setting")
	}
	if _, reads, refreshes := reader.counts(); reads != 2 || refreshes != 1 {
		t.Fatal("expected two synchronous reads and one refresh after reactivation")
	}
	clock.Advance(piiActiveWindow)
	a.refreshPIISettings(t.Context())
	reader.setAnswer(func([]string) (map[string]PIIRead, error) { return nil, errors.New("unavailable") })
	if r := read(); r != (PIIReading{State: PIIRefreshFailed, Age: piiActiveWindow}) {
		t.Fatalf("failed read did not retain the newer off setting: %+v", r)
	}
}

func TestPIIIdleOffFailedReadUsesLastSuccessfulRefresh(t *testing.T) {
	const grace = 5 * time.Minute
	for _, tc := range []struct {
		name string
		age  time.Duration
	}{
		{"within grace", grace - time.Nanosecond},
		{"at grace limit", grace},
		{"past grace", grace + time.Nanosecond},
	} {
		t.Run(tc.name, func(t *testing.T) {
			clock := newPIIClock()
			// B has a known OFF; A's setting has never been returned.
			reader := &fakePIIReader{answer: func([]string) (map[string]PIIRead, error) {
				return map[string]PIIRead{piiVisibleB: {Known: true}}, nil
			}}
			a, result := newPIIAuth(clock, reader, defaultPIIMaxAge)
			a.cfg.CacheTTL = grace
			read := func() map[string]PIIReading {
				return a.ProjectPIIRedactions(t.Context(), piiKey, result, []string{piiVisibleA, piiVisibleB})
			}
			got := read()
			if got[piiVisibleB] != (PIIReading{State: PIIFresh}) || got[piiVisibleA] != (PIIReading{State: PIINeverRead}) {
				t.Fatalf("initial readings = %+v", got)
			}
			// Last use and last success are different: the final active tick
			// refreshes B just before the projects go idle.
			clock.Advance(piiActiveWindow - time.Second)
			a.refreshPIISettings(t.Context())
			clock.Advance(2 * time.Second)
			a.refreshPIISettings(t.Context())
			clock.Advance(tc.age - 2*time.Second)
			a.refreshPIISettings(t.Context())
			if _, _, refreshes := reader.counts(); refreshes != 1 {
				t.Fatalf("background reads = %d, want only the last active tick", refreshes)
			}
			reader.setAnswer(func([]string) (map[string]PIIRead, error) { return nil, errors.New("unavailable") })
			got = read()
			if r := got[piiVisibleB]; r != (PIIReading{State: PIIRefreshFailed, Age: tc.age}) {
				t.Fatalf("idle off after failed read = %+v, want refresh_failed of age %v", r, tc.age)
			}
			if r := got[piiVisibleA]; r != (PIIReading{State: PIINeverRead}) {
				t.Fatalf("unresolved project after failed read = %+v", r)
			}
		})
	}
}

func TestPIIDormantOffHistoryIsBounded(t *testing.T) {
	var s piiStore
	t0 := newPIIClock().Now()
	now := t0.Add(2 * piiActiveWindow)
	const grace = piiActiveWindow
	put := func(id string, read PIIRead, at time.Time) {
		s.touchInWorkspace("ws", id, false, at)
		s.put(id, read, at)
	}
	off := PIIRead{Known: true}
	put("old", off, t0)
	put("returning", off, t0)
	s.active(now, grace)
	s.touch("returning", false, now)

	put("in-grace", off, now.Add(-grace))
	put("on", PIIRead{Known: true, Enabled: true}, t0)
	for i := range maxDormantOffPerWorkspace {
		put(strconv.Itoa(i), off, t0)
	}
	if ids := s.active(now, grace); len(ids) != 1 || ids[0] != "returning" {
		t.Fatalf("expected only the returning project to refresh, got %d ids", len(ids))
	}
	if len(s.m) != maxDormantOffPerWorkspace+3 || s.get("old").known {
		t.Fatal("past-grace history did not evict its oldest idle off reading")
	}
	if !s.get("in-grace").known || !s.get("on").enabled || !s.get("returning").known {
		t.Fatal("past-grace eviction displaced a protected reading")
	}
	s.active(now.Add(time.Nanosecond), grace)
	if len(s.m) != maxDormantOffPerWorkspace+2 || !s.get("in-grace").known {
		t.Fatal("the newly expired reading did not enter the bounded history")
	}
}

func TestPIIDormantOffHistoryIsIsolatedByWorkspace(t *testing.T) {
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(func(string) (PIIRead, error) { return PIIRead{Known: true}, nil })}
	a, quiet := newPIIAuth(clock, reader, defaultPIIMaxAge)
	a.cfg.CacheTTL = time.Minute
	busy := &ResolveResult{OrgID: quiet.OrgID, WorkspaceID: "ws-busy", Projects: map[string]string{"old": "old"}}
	ids := make([]string, maxDormantOffPerWorkspace)
	for i := range ids {
		ids[i] = strconv.Itoa(i)
		busy.Projects[ids[i]] = ids[i]
	}
	const busyKey = "ck-busy"
	a.cache.putPositive(busyKey, busy)
	read := func(key string, result *ResolveResult, id string) PIIReading {
		return a.ProjectPIIRedactions(t.Context(), key, result, []string{id})[id]
	}
	if read(piiKey, quiet, piiVisibleB) != (PIIReading{State: PIIFresh}) || read(busyKey, busy, "old") != (PIIReading{State: PIIFresh}) {
		t.Fatal("expected an initial off reading in each workspace")
	}
	clock.Advance(piiActiveWindow)
	a.refreshPIISettings(t.Context())

	// Both originals are dormant before the busy workspace adds a full list.
	got := a.ProjectPIIRedactions(t.Context(), busyKey, busy, ids)
	for _, id := range ids {
		if got[id] != (PIIReading{State: PIIFresh}) {
			t.Fatal("expected an off reading for every new project")
		}
	}
	clock.Advance(piiActiveWindow)
	a.refreshPIISettings(t.Context())
	reader.setAnswer(func([]string) (map[string]PIIRead, error) { return nil, errors.New("unavailable") })
	if r := read(piiKey, quiet, piiVisibleB); r != (PIIReading{State: PIIRefreshFailed, Age: 2 * piiActiveWindow}) {
		t.Fatalf("quiet workspace lost its past-grace reading: %+v", r)
	}
	if r := read(busyKey, busy, "old"); r != (PIIReading{State: PIINeverRead}) {
		t.Fatalf("displaced project did not require a successful read: %+v", r)
	}
}

func TestPIIDormantOffTotalLimit(t *testing.T) {
	var s piiStore
	at := newPIIClock().Now()
	now := at.Add(piiActiveWindow)
	put := func(workspace, id string) {
		s.touchInWorkspace(workspace, id, false, at)
		s.put(id, PIIRead{Known: true}, at)
	}
	for i := range maxDormantOffTotal {
		workspace := strconv.Itoa(i)
		put(workspace, "old-"+workspace)
	}
	s.active(now, 0)
	put("0", "replacement")
	put("new-workspace", "extra")
	s.active(now, 0)
	if len(s.m) != maxDormantOffTotal || len(s.dormantOff) != maxDormantOffTotal || s.dormantCount != maxDormantOffTotal {
		t.Fatal("the total history limit was not maintained")
	}
	if !s.get("replacement").known || s.get("old-0").known || s.get("extra").known {
		t.Fatal("a full history must replace only a reading from the same workspace")
	}

	// Reactivating the only entry frees both the list and its slot.
	s.touch("replacement", false, now)
	if _, ok := s.dormantOff["0"]; ok {
		t.Fatal("empty workspace history was retained")
	}
	put("new-workspace", "extra")
	s.active(now, 0)
	if s.get("extra").dormant == nil || s.dormantCount != maxDormantOffTotal {
		t.Fatal("new workspace did not take the freed slot")
	}
}

// Unread ids not used for piiActiveWindow leave the refresh set and the store.
func TestPIIActiveForgetsUnusedIDs(t *testing.T) {
	var s piiStore
	t0 := newPIIClock().Now()
	s.touch("old", false, t0)
	s.touch("recent", true, t0.Add(5*time.Minute))
	if got := s.active(t0.Add(12*time.Minute), 5*time.Minute); len(got) != 1 || got[0] != "recent" {
		t.Fatalf("active = %v, want [recent]", got)
	}
	if got := s.get("old"); !got.lastUsed.IsZero() {
		t.Fatalf("an unused entry was kept: %+v", got)
	}
	if got := s.get("recent"); !got.hidden {
		t.Fatalf("the hidden mark was lost: %+v", got)
	}
}

// Routing registers the hidden project, on the path that maps it and on the
// path that finds it known, so the refresh keeps reading its setting.
func TestRouteSimulationRegistersTheHiddenProjectForPIIReads(t *testing.T) {
	sim := &routeSim{project: hiddenProject()}
	a, _ := newRouter(t, sim)
	clock := newPIIClock()
	a.clock = clock.Now
	reader := &fakePIIReader{answer: piiAnswer(piiOn)}
	a.piiReader = reader
	result := sandboxResult()
	a.cache.putPositive("ck", result)
	ctx := context.Background()
	start := clock.Now()

	if _, err := a.RouteSimulation(ctx, "ck", routeTraces("customer-prod"), result); err != nil {
		t.Fatal(err)
	}
	if got := a.pii.get(routeHiddenID); !got.hidden || !got.lastUsed.Equal(start) {
		t.Fatalf("after mapping: %+v", got)
	}

	clock.Advance(9 * time.Minute)
	if _, err := a.RouteSimulation(ctx, "ck", routeTraces("customer-prod"), result); err != nil {
		t.Fatal(err)
	}
	if sim.callCount() != 1 {
		t.Fatalf("project made %d times, want the known path", sim.callCount())
	}
	// 15 minutes after the first route: only the second one keeps it active.
	clock.Advance(6 * time.Minute)
	if got := a.pii.active(clock.Now(), a.cfg.CacheTTL); len(got) != 1 || got[0] != routeHiddenID {
		t.Fatalf("active = %v, want the hidden project", got)
	}
	if r := a.ProjectPIIRedactions(ctx, "ck", result, []string{routeHiddenID})[routeHiddenID]; r.State != PIIFresh || !r.Enabled {
		t.Fatalf("hidden project reading = %+v", r)
	}
}

func TestWatchPIISettingsRefreshesUntilCancelled(t *testing.T) {
	var none *Authenticator
	none.WatchPIISettings(context.Background())
	(&Authenticator{}).WatchPIISettings(context.Background())

	refreshed := make(chan []string, 1)
	reader := &fakePIIReader{answer: piiAnswer(piiOn)}
	reader.refresh = func(ids []string) (map[string]PIIRead, error) {
		select {
		case refreshed <- ids:
		default:
		}
		return piiAnswer(piiOn)(ids)
	}
	a := &Authenticator{
		cache:     newCache(5*time.Minute, time.Hour),
		log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		piiReader: reader,
	}
	a.cfg.PIIMaxAge = 20 * time.Millisecond
	a.pii.touch(piiVisibleA, false, time.Now())

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() {
		a.WatchPIISettings(ctx)
		close(done)
	}()
	select {
	case ids := <-refreshed:
		if len(ids) != 1 || ids[0] != piiVisibleA {
			t.Fatalf("refreshed %v", ids)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the loop never refreshed")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the loop did not stop")
	}
	if got := a.pii.get(piiVisibleA); !got.known || !got.enabled {
		t.Fatalf("stored = %+v", got)
	}
}

// piiEffectiveQuery is one literal, so it can be read from the source as the
// platform's test does, and it carries the shared setting expression for the
// project's name and for each source's name.
func TestPIIEffectiveQueryUsesTheSharedPIIRedactionExpr(t *testing.T) {
	source, err := os.ReadFile("pgresolver.go")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile("(?s)const piiEffectiveQuery = `(.*?)`").FindSubmatch(source)
	if m == nil || string(m[1]) != piiEffectiveQuery {
		t.Fatal("piiEffectiveQuery must be one backtick literal in pgresolver.go")
	}
	flag := "AND (" + projectPIIRedactionExpr + ")"
	if n := strings.Count(piiEffectiveQuery, flag); n != 2 {
		t.Errorf("piiEffectiveQuery has the setting expression %d times, want 2", n)
	}
	if n := strings.Count(piiNameWideQuery, flag); n != 1 {
		t.Errorf("piiNameWideQuery has the setting expression %d times, want 1", n)
	}
	if n := strings.Count(piiEffectiveQuery, "workspace_id IS NOT DISTINCT FROM"); n != 2 {
		t.Errorf("piiEffectiveQuery matches workspaces %d times with IS NOT DISTINCT FROM, want 2", n)
	}
	if n := strings.Count(piiEffectiveQuery, "accounts_workspace"); n != 2 {
		t.Errorf("piiEffectiveQuery checks accounts_workspace %d times for NULL-workspace default inheritance, want 2", n)
	}
	if n := strings.Count(piiNameWideQuery, "accounts_workspace"); n != 1 {
		t.Errorf("piiNameWideQuery checks accounts_workspace %d times for NULL-workspace default inheritance, want 1", n)
	}
	for name, q := range map[string]string{"piiEffectiveQuery": piiEffectiveQuery, "piiNameWideQuery": piiNameWideQuery} {
		if strings.Count(q, "$1") != 1 || strings.Contains(q, "$2") || strings.Contains(q, "%") {
			t.Errorf("%s must use $1 once, no other parameter and no percent sign", name)
		}
	}
	for _, s := range []string{"simulation_agent_id", "simulate_agent_definition", "tracer_observability_provider"} {
		if !strings.Contains(piiEffectiveQuery, s) {
			t.Errorf("piiEffectiveQuery does not read %s", s)
		}
		if strings.Contains(piiNameWideQuery, s) {
			t.Errorf("the fallback reads %s, which may be missing", s)
		}
	}
}
