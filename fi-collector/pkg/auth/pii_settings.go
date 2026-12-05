package auth

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"sync"
	"time"
)

const (
	// defaultPIIMaxAge is Config.PIIMaxAge when unset; minPIIMaxAge is the
	// least that Config.defaults keeps.
	defaultPIIMaxAge = 30 * time.Second
	minPIIMaxAge     = time.Second

	// piiActiveWindow is how long a project id stays in the refresh set after
	// it was last used.
	piiActiveWindow = 10 * time.Minute

	// piiReadTimeout bounds the synchronous read that readers wait on.
	piiReadTimeout = 2 * time.Second

	// piiStatementTimeout bounds the background refresh on the write pool,
	// which project auto-create shares: opening a connection when the pool
	// is below capacity, and each statement. The refresh never waits for a
	// connection that is in use, and holds the one it takes briefly.
	piiStatementTimeout = 2 * time.Second
)

// errPIIPoolBusy means the write pool was at capacity with no idle
// connection, so a background refresh sent nothing.
var errPIIPoolBusy = errors.New("project PII settings refresh skipped: write pool busy")

// PIIState says how far a PIIReading may be used as the setting. PIIFresh
// is the current setting. PIIStale carries the last setting read and its Age,
// for a caller that accepts a setting up to an age of its own choosing. No
// other state, including the zero value, which is none of the states below,
// carries a setting.
type PIIState int

const (
	// PIIFresh: read from the primary less than PIIMaxAge ago.
	PIIFresh PIIState = iota + 1
	// PIIStale: known, but read PIIMaxAge or more ago. It is also the state
	// of a known setting whose read in this call failed or did not finish:
	// the last value read and its Age are kept.
	PIIStale
	// PIINeverRead: no setting is known. The id was never read, or its last
	// read found no live project (deleted or missing), or could not evaluate
	// its setting.
	PIINeverRead
	// PIIRefreshFailed: the read this call needed failed or did not finish
	// before the caller's context ended, and no setting is known.
	PIIRefreshFailed
	// PIIOutOfScope: the id is not a project of the caller's authentication
	// result and workspace.
	PIIOutOfScope
)

func (s PIIState) String() string {
	switch s {
	case PIIFresh:
		return "fresh"
	case PIIStale:
		return "stale"
	case PIINeverRead:
		return "never_read"
	case PIIRefreshFailed:
		return "refresh_failed"
	case PIIOutOfScope:
		return "out_of_scope"
	}
	return fmt.Sprintf("PIIState(%d)", int(s))
}

// PIIReading is one project's PII redaction setting as ProjectPIIRedactions
// found it. Enabled is the setting last read, false when none was; it is a
// setting only when State is PIIFresh or PIIStale. Age is how long before the
// answer that read was taken, 0 when there was none.
type PIIReading struct {
	Enabled bool
	State   PIIState
	Age     time.Duration
}

// piiSettingsReader reads effective PII redaction settings from the primary.
// PGResolver is the implementation.
type piiSettingsReader interface {
	ReadProjectPIIRedaction(ctx context.Context, ids []string) (map[string]PIIRead, error)
	// ReadProjectPIIRedactionIfIdle never waits for a connection in use: it
	// returns errPIIPoolBusy when the pool is at capacity with none idle.
	ReadProjectPIIRedactionIfIdle(ctx context.Context, ids []string) (map[string]PIIRead, error)
}

var _ piiSettingsReader = (*PGResolver)(nil)

// piiSetting is one project's entry in piiStore.
type piiSetting struct {
	enabled  bool
	known    bool
	hidden   bool
	readAt   time.Time // when the read began; zero: never read
	lastUsed time.Time
}

// needsRead reports whether the entry has no reading that is fresh at now. A
// recent read that found no live project needs none: it stays unknown until
// it ages out, so a deleted project costs no statement per batch.
func (s piiSetting) needsRead(now time.Time, maxAge time.Duration) bool {
	return s.readAt.IsZero() || now.Sub(s.readAt) >= maxAge
}

// reading is the entry as a reader sees it at now. It is fresh only while
// now - readAt < maxAge, so it is never fresh at exactly maxAge.
func (s piiSetting) reading(now time.Time, maxAge time.Duration) PIIReading {
	if s.readAt.IsZero() {
		return PIIReading{State: PIINeverRead}
	}
	r := PIIReading{Enabled: s.known && s.enabled, Age: now.Sub(s.readAt)}
	switch {
	case !s.known:
		r.State = PIINeverRead
	case r.Age < maxAge:
		r.State = PIIFresh
	default:
		r.State = PIIStale
	}
	return r
}

// piiStore holds the PII redaction settings of the projects this process
// used, keyed by project id, for every key: an id names one project, and
// ProjectPIIRedactions checks the caller's scope before reading it. Only
// reads from the primary fill it. Times come from the Authenticator's clock;
// none is ever compared with another process's. The zero value is ready to
// use.
type piiStore struct {
	mu      sync.Mutex
	m       map[string]*piiSetting
	flights map[string]*piiFlight
}

// piiFlight is one synchronous read in progress. Its results are stored, and
// err is set, before done is closed.
type piiFlight struct {
	done chan struct{}
	err  error
}

// entryLocked returns id's entry, creating it; s.mu must be held.
func (s *piiStore) entryLocked(id string) *piiSetting {
	e, ok := s.m[id]
	if !ok {
		if s.m == nil {
			s.m = make(map[string]*piiSetting)
		}
		e = &piiSetting{}
		s.m[id] = e
	}
	return e
}

// put stores a read that began at readAt. It is kept only when readAt is
// after that of the stored read, so a read that began earlier never replaces
// one that began later, whatever order they finish in. It reports whether the
// read was kept.
func (s *piiStore) put(id string, read PIIRead, readAt time.Time) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	e, existed := s.m[id]
	if existed && !readAt.After(e.readAt) {
		return false
	}
	if !existed {
		e = s.entryLocked(id)
		e.lastUsed = readAt
	}
	e.enabled, e.known, e.readAt = read.Known && read.Enabled, read.Known, readAt
	e.hidden = e.hidden || read.Hidden
	return true
}

// touch marks id as used at now, so the refresh keeps reading it, and
// returns its entry.
func (s *piiStore) touch(id string, hidden bool, now time.Time) piiSetting {
	s.mu.Lock()
	defer s.mu.Unlock()
	e := s.entryLocked(id)
	if now.After(e.lastUsed) {
		e.lastUsed = now
	}
	e.hidden = e.hidden || hidden
	return *e
}

// get returns id's entry, the zero entry when there is none.
func (s *piiStore) get(id string) piiSetting {
	s.mu.Lock()
	defer s.mu.Unlock()
	if e, ok := s.m[id]; ok {
		return *e
	}
	return piiSetting{}
}

// active returns the ids used within piiActiveWindow before now, sorted, and
// forgets every other entry.
func (s *piiStore) active(now time.Time) []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	ids := make([]string, 0, len(s.m))
	for id, e := range s.m {
		if now.Sub(e.lastUsed) < piiActiveWindow {
			ids = append(ids, id)
			continue
		}
		delete(s.m, id)
	}
	sort.Strings(ids)
	return ids
}

// claim starts a read of every id in ids that no read is in flight for and
// that still needs one at now; that is checked under the lock put takes, so
// a read that finished meanwhile is not repeated. It returns the ids the
// caller must read under the flight it now owns (nil when there are none),
// and the flight to wait on for every id that has one.
func (s *piiStore) claim(
	ids []string, now time.Time, maxAge time.Duration,
) (own []string, mine *piiFlight, waits map[string]*piiFlight) {
	s.mu.Lock()
	defer s.mu.Unlock()
	waits = make(map[string]*piiFlight, len(ids))
	for _, id := range ids {
		if _, seen := waits[id]; seen {
			continue
		}
		if f, ok := s.flights[id]; ok {
			waits[id] = f
			continue
		}
		if e, ok := s.m[id]; ok && !e.needsRead(now, maxAge) {
			continue
		}
		if mine == nil {
			mine = &piiFlight{done: make(chan struct{})}
		}
		if s.flights == nil {
			s.flights = make(map[string]*piiFlight)
		}
		s.flights[id] = mine
		waits[id] = mine
		own = append(own, id)
	}
	return own, mine, waits
}

// finish ends flight f for ids, whose results are already stored.
func (s *piiStore) finish(ids []string, f *piiFlight, err error) {
	s.mu.Lock()
	for _, id := range ids {
		if s.flights[id] == f {
			delete(s.flights, id)
		}
	}
	s.mu.Unlock()
	f.err = err
	close(f.done)
}

// now is the Authenticator's clock.
func (a *Authenticator) now() time.Time {
	if a.clock != nil {
		return a.clock()
	}
	return time.Now()
}

// piiMaxAge is Config.PIIMaxAge, read at use so that it is never captured
// before a caller sets it.
func (a *Authenticator) piiMaxAge() time.Duration {
	if a.cfg.PIIMaxAge > 0 {
		return a.cfg.PIIMaxAge
	}
	return defaultPIIMaxAge
}

// ProjectPIIRedactions returns the PII redaction setting of each id, for a
// request authenticated as result under cacheKey. It is the only reader of
// these settings.
//
// Only a PIIFresh or PIIStale reading carries a setting; callers MUST NOT
// treat any other reading as off. A PIIFresh reading began on the primary
// less than PIIMaxAge before this call answered. A PIIStale reading began
// Age before it, and how old a setting a caller accepts is the caller's
// policy.
//
// An id is PIIOutOfScope unless result is still the live cache entry for
// cacheKey and maps a project name, visible or hidden, to the id in
// result.WorkspaceID. Requiring the live entry is deliberate: once a key's
// entry is revoked, expires or is replaced, a request still holding the old
// result redacts, at the cost of over-redacting batches that straddle a key
// refresh.
//
// The in-scope ids that are missing or not fresh are read in one synchronous
// statement on the primary. Reads are shared per id: an id another caller is
// already reading is waited for, not read again. When the read of an id
// fails, or ctx ends first, it is PIIStale if a setting of it is known (with
// the last value and its Age), and PIIRefreshFailed otherwise. After such a
// read, every in-scope id is judged again at the time of the answer.
func (a *Authenticator) ProjectPIIRedactions(
	ctx context.Context, cacheKey string, result *ResolveResult, ids []string,
) map[string]PIIReading {
	out := make(map[string]PIIReading, len(ids))
	if a == nil {
		for _, id := range ids {
			out[id] = PIIReading{State: PIIOutOfScope}
		}
		return out
	}
	var visible, hidden map[string]struct{}
	if a.cache.projectEntry(cacheKey, result) != nil {
		visible, _ = result.ProjectIDsInWorkspace(result.WorkspaceID)
		hidden, _ = result.HiddenProjectIDsInWorkspace(result.WorkspaceID)
	}

	now, maxAge := a.now(), a.piiMaxAge()
	var inScope, need []string
	for _, id := range ids {
		if _, seen := out[id]; seen {
			continue
		}
		_, isVisible := visible[id]
		_, isHidden := hidden[id]
		if id == "" || (!isVisible && !isHidden) {
			out[id] = PIIReading{State: PIIOutOfScope}
			continue
		}
		inScope = append(inScope, id)
		setting := a.pii.touch(id, isHidden, now)
		if setting.needsRead(now, maxAge) {
			// Replaced once the read below is done.
			out[id] = PIIReading{State: PIIRefreshFailed}
			need = append(need, id)
			continue
		}
		out[id] = setting.reading(now, maxAge)
	}
	if len(need) == 0 {
		return out
	}

	failed := a.readPIISettings(ctx, need)
	// The read may have taken a while, so every in-scope id is judged again
	// at the time of the answer, not only the ids that were read: one that
	// was fresh when the call began may have aged out since.
	now = a.now()
	for _, id := range inScope {
		reading := a.pii.get(id).reading(now, maxAge)
		// A known setting whose read failed stays stale, with its last value
		// and age; only an id with no known setting is a failed read.
		if reading.State != PIIFresh && reading.State != PIIStale && failed[id] {
			reading.State = PIIRefreshFailed
		}
		out[id] = reading
	}
	return out
}

// readPIISettings reads ids from the primary, with at most one read per id in
// flight across all callers, and waits for those reads. It returns the ids
// whose read failed or was not waited for to the end.
func (a *Authenticator) readPIISettings(ctx context.Context, ids []string) map[string]bool {
	failed := make(map[string]bool)
	if a.piiReader == nil {
		for _, id := range ids {
			failed[id] = true
		}
		return failed
	}
	own, mine, waits := a.pii.claim(ids, a.now(), a.piiMaxAge())
	if mine != nil {
		go a.runPIIRead(context.WithoutCancel(ctx), own, mine)
	}
	for _, id := range ids {
		f, ok := waits[id]
		if !ok {
			continue
		}
		select {
		case <-f.done:
			if f.err != nil {
				failed[id] = true
			}
		case <-ctx.Done():
			failed[id] = true
		}
	}
	return failed
}

// runPIIRead is one shared synchronous read. It runs under its own deadline,
// not a caller's, so a caller that stops waiting does not fail the others.
// readAt is taken before the statement is sent, so the statement's snapshot
// is never older than the time the reading is stored under.
func (a *Authenticator) runPIIRead(ctx context.Context, ids []string, f *piiFlight) {
	ctx, cancel := context.WithTimeout(ctx, piiReadTimeout)
	defer cancel()
	readAt := a.now()
	reads, err := a.piiReader.ReadProjectPIIRedaction(ctx, ids)
	if err != nil {
		a.logPIIFailure("read", "project PII setting read failed", err)
	} else {
		for id, read := range reads {
			a.pii.put(id, read, readAt)
		}
	}
	a.pii.finish(ids, f, err)
}

// WatchPIISettings re-reads, every PIIMaxAge/2, the settings of every project
// used within piiActiveWindow, so that a project in steady use stays fresh
// without a synchronous read, and one failed tick still leaves another before
// its setting ages out. It needs no Redis. Blocks until ctx is cancelled.
func (a *Authenticator) WatchPIISettings(ctx context.Context) {
	if a == nil || a.piiReader == nil {
		return
	}
	ticker := time.NewTicker(max(a.piiMaxAge()/2, time.Millisecond))
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			a.refreshPIISettings(ctx)
		}
	}
}

// refreshPIISettings is one tick of WatchPIISettings. It never waits for a
// write-pool connection in use: with the pool at capacity and none idle the
// tick is skipped, and a setting that ages out meanwhile is read
// synchronously by the next caller that needs it.
func (a *Authenticator) refreshPIISettings(ctx context.Context) {
	ids := a.pii.active(a.now())
	if len(ids) == 0 {
		return
	}
	readAt := a.now()
	reads, err := a.piiReader.ReadProjectPIIRedactionIfIdle(ctx, ids)
	if err != nil {
		if ctx.Err() == nil {
			// A busy pool has a key of its own, so that it never hides a
			// failed statement within the same minute.
			kind := "refresh"
			if errors.Is(err, errPIIPoolBusy) {
				kind = "refresh_busy"
			}
			a.logPIIFailure(kind, "project PII settings refresh skipped", err)
		}
		return
	}
	for id, read := range reads {
		a.pii.put(id, read, readAt)
	}
}

// logPIIFailure logs a failed read at most once a minute per kind.
func (a *Authenticator) logPIIFailure(kind, msg string, err error) {
	if !a.piiLog.Allow("pii\x00"+kind, a.now()) {
		return
	}
	level := slog.LevelWarn
	if errors.Is(err, errPIIPoolBusy) {
		level = slog.LevelInfo
	}
	a.logger().Log(context.Background(), level, msg, "err", err)
}
