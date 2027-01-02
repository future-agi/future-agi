package auth

import (
	"container/list"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"sync"
	"time"

	"github.com/google/uuid"
)

const (
	// defaultPIIMaxAge is Config.PIIMaxAge when unset; minPIIMaxAge is the
	// least that Config.defaults keeps.
	defaultPIIMaxAge = 30 * time.Second
	minPIIMaxAge     = time.Second

	// piiActiveWindow is how long a project id stays in the refresh set after
	// it was last used.
	piiActiveWindow = 10 * time.Minute

	// Past-grace OFF history holds at most 4,096 projects per workspace and
	// 8,192 per process. Empty lists are removed, so the workspace map
	// cannot outgrow the retained history.
	// Entries still eligible for a grace pass do not count toward either limit.
	maxDormantOffPerWorkspace = 4096
	maxDormantOffTotal        = 2 * maxDormantOffPerWorkspace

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

// PIIState distinguishes a successful primary read from a failed refresh,
// an unresolved first read, and a change of authentication scope.
type PIIState int

const (
	// PIIFresh: read from the primary less than PIIMaxAge ago.
	PIIFresh PIIState = iota + 1
	// PIIStale: the successful read aged out during this call.
	PIIStale
	// PIINeverRead: there is no known setting. Deleted distinguishes a
	// confirmed absent project from a read to retry.
	PIINeverRead
	// PIIRefreshFailed: a setting is known but its refresh failed. Age
	// is still measured from the last successful statement, not the retry.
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

// PIIReading carries the last successful setting for Fresh, Stale and
// RefreshFailed. Age is measured from the start of the successful statement.
// Deleted is set only after a successful lookup found no live project. HideIO
// is set only with Enabled: the project's redaction mode is hide_io.
type PIIReading struct {
	Enabled bool
	HideIO  bool
	Deleted bool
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
	enabled     bool
	hideIO      bool // only with enabled
	known       bool
	deleted     bool
	hidden      bool
	readAt      time.Time // start of last successful statement; zero: never read
	failedAt    time.Time // start of latest failed refresh, never used to measure grace
	lastUsed    time.Time
	workspaceID string        // from the scoped authentication result, not the setting read
	dormant     *list.Element // position in this workspace's past-grace OFF history, if any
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
	// The last known mode applies as long as the last known on setting does.
	r.HideIO = r.Enabled && s.hideIO
	switch {
	case !s.known:
		r.State, r.Deleted = PIINeverRead, s.deleted
	case s.failedAt.After(s.readAt):
		// Even a failure inside maxAge uses the failed-read grace, not a
		// fresh pass. CacheTTL can be shorter than the PIIMaxAge floor.
		r.State = PIIRefreshFailed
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
	mu           sync.Mutex
	m            map[string]*piiSetting
	sweepSet     map[string]struct{}   // active projects and idle OFF entries still within grace
	dormantOff   map[string]*list.List // by workspace, oldest admission first in each list
	dormantCount int                   // total entries across the lists
	flights      map[string]*piiFlight
}

// piiFlight is one synchronous read in progress. Its results, including
// failures, are recorded in the store before done is closed.
type piiFlight struct {
	done chan struct{}
}

// entryLocked returns id's entry, creating it and scheduling an activity
// check if necessary; s.mu must be held.
func (s *piiStore) entryLocked(id string) *piiSetting {
	e, ok := s.m[id]
	if !ok {
		if s.m == nil {
			s.m = make(map[string]*piiSetting)
			s.sweepSet = make(map[string]struct{})
		}
		e = &piiSetting{}
		s.m[id] = e
	} else if e.dormant != nil {
		history := s.dormantOff[e.workspaceID]
		history.Remove(e.dormant)
		e.dormant = nil
		s.dormantCount--
		if history.Len() == 0 {
			delete(s.dormantOff, e.workspaceID)
		}
	}
	s.sweepSet[id] = struct{}{}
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
	e = s.entryLocked(id)
	if !existed {
		e.lastUsed = readAt
	}
	e.enabled, e.known, e.readAt = read.Known && read.Enabled, read.Known, readAt
	e.hideIO = e.enabled && read.HideIO
	e.deleted = !read.Known && !read.Hidden
	e.hidden = e.hidden || read.Hidden
	return true
}

// noteFailure distinguishes a setting that aged out during another project's
// read from one whose background refresh failed. It never advances readAt.
func (s *piiStore) noteFailure(ids []string, at time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, id := range ids {
		if e := s.m[id]; e != nil && at.After(e.failedAt) {
			e.failedAt = at
		}
	}
}

// putReadings applies the primary's answer. An omitted id is an incomplete
// read, not confirmation that the project disappeared. Keep its last success
// and classify the attempt as failed for every caller, including later ones.
func (s *piiStore) putReadings(ids []string, reads map[string]PIIRead, at time.Time) {
	var missing []string
	for _, id := range ids {
		read, ok := reads[id]
		if ok && !read.Known && !read.Hidden {
			// The primary reader also returns an empty entry for ids it
			// could not query. Only canonical ids were sent to PostgreSQL.
			parsed, err := uuid.Parse(id)
			ok = err == nil && parsed.String() == id
		}
		if !ok {
			missing = append(missing, id)
			continue
		}
		s.put(id, read, at)
	}
	if len(missing) != 0 {
		s.noteFailure(missing, at)
	}
}

// touch registers activity without changing the project's workspace.
func (s *piiStore) touch(id string, hidden bool, now time.Time) piiSetting {
	return s.touchInWorkspace("", id, hidden, now)
}

// touchInWorkspace marks id as used and records its workspace when known.
func (s *piiStore) touchInWorkspace(workspaceID, id string, hidden bool, now time.Time) piiSetting {
	s.mu.Lock()
	defer s.mu.Unlock()
	e := s.entryLocked(id)
	if workspaceID != "" {
		e.workspaceID = workspaceID
	}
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

// retainOffLocked admits a past-grace OFF entry to its workspace's history.
// At either limit a workspace may replace only its own oldest reading.
// Without a scoped workspace, or room to start its list, forget the entry:
// a returning project needs a successful read. The caller holds s.mu.
func (s *piiStore) retainOffLocked(id string, e *piiSetting) {
	history := s.dormantOff[e.workspaceID]
	if history == nil {
		if e.workspaceID == "" || s.dormantCount >= maxDormantOffTotal {
			delete(s.m, id)
			return
		}
		if s.dormantOff == nil {
			s.dormantOff = make(map[string]*list.List)
		}
		history = list.New()
		s.dormantOff[e.workspaceID] = history
	} else if history.Len() >= maxDormantOffPerWorkspace || s.dormantCount >= maxDormantOffTotal {
		oldest := history.Remove(history.Front()).(string)
		delete(s.m, oldest)
		s.dormantCount--
	}
	e.dormant = history.PushBack(id)
	s.dormantCount++
}

// active returns only recently used ids for refresh. An idle opt-in stays
// known until a newer primary answer clears it. Keep an idle OFF through its
// grace period, then retain a bounded history so a failed read on return can
// still redact. If capacity displaces its history, require a new primary read.
func (s *piiStore) active(now time.Time, grace time.Duration) []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	var ids []string
	for id := range s.sweepSet {
		e := s.m[id]
		if now.Sub(e.lastUsed) < piiActiveWindow {
			ids = append(ids, id)
			continue
		}
		switch {
		case !e.known:
			delete(s.m, id)
		case !e.enabled:
			if now.Sub(e.readAt) <= grace {
				continue // revisit for eviction, but do not refresh
			}
			s.retainOffLocked(id, e)
		}
		delete(s.sweepSet, id)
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
func (s *piiStore) finish(ids []string, f *piiFlight) {
	s.mu.Lock()
	for _, id := range ids {
		if s.flights[id] == f {
			delete(s.flights, id)
		}
	}
	close(f.done)
	s.mu.Unlock()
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

// PIIReadLimits reports the exclusive stale-race age limit and the inclusive
// failed-read grace limit. Neither interval starts over after a read failure.
func (a *Authenticator) PIIReadLimits() (raceLimit, grace time.Duration) {
	if a == nil {
		return 0, 0
	}
	return a.piiMaxAge() + piiReadTimeout, a.cfg.CacheTTL
}

// piiRowSetting interprets one row from the primary. Without source links,
// a live hidden project's effective setting cannot be proved off: redact.
// Deleted rows and absent rows have the same (empty) result.
func piiRowSetting(deleted, hidden, enabled, withSources bool) PIIRead {
	if deleted {
		return PIIRead{}
	}
	return PIIRead{Known: true, Hidden: hidden, Enabled: enabled || (hidden && !withSources)}
}

// ProjectPIIRedactions reads effective settings for the live authentication
// result. A lost generation (including a replaced key) or a project outside
// its workspace requires an authentication restart, not a policy decision.
// In scope, a last-known on always redacts. Fresh off passes. A stale off
// passes only for the bounded race in which it aged out while answering.
// A failed refresh of a known off passes within one cache TTL of the last
// successful read; beyond the grace it redacts. Both decisions are counted.
// Without a successful setting, retry unless the project was confirmed
// deleted. Drop deleted projects and report unresolved spans in mixed batches
// via partial success. Synchronous primary reads are shared per project.
func (a *Authenticator) ProjectPIIRedactions(
	ctx context.Context, cacheKey string, result *ResolveResult, ids []string,
) map[string]PIIReading {
	out := make(map[string]PIIReading, len(ids))
	for _, id := range ids {
		out[id] = PIIReading{State: PIIOutOfScope}
	}
	if a == nil || len(out) == 0 {
		return out
	}
	entry := a.cache.projectEntry(cacheKey, result)
	if entry == nil {
		return out
	}
	scope := result.piiScope(out)
	now, maxAge := a.now(), a.piiMaxAge()
	var need []string
	for id, hidden := range scope {
		if a.pii.touchInWorkspace(result.WorkspaceID, id, hidden, now).needsRead(now, maxAge) {
			need = append(need, id)
		}
	}
	var failed map[string]bool
	if len(need) != 0 {
		failed = a.readPIISettings(ctx, need)
		// A project-delete notification can remove a mapping in place while
		// the read waits, without replacing the key's cache entry.
		current := result.piiScope(out)
		for id := range scope {
			if _, ok := current[id]; !ok {
				delete(scope, id)
			}
		}
	}

	// Judge all ages at the answer, including the cache-hit projects of a
	// batch that waited. No database read or auth restart holds this lock.
	a.pii.mu.Lock()
	defer a.pii.mu.Unlock()
	if a.cache.projectEntry(cacheKey, result) != entry {
		return out
	}
	now = a.now()
	for id := range scope {
		r := PIIReading{State: PIINeverRead}
		if e := a.pii.m[id]; e != nil {
			r = e.reading(now, maxAge)
			if r.State == PIIStale && failed[id] {
				r.State = PIIRefreshFailed
			}
		}
		out[id] = r
	}
	return out
}

// piiScope snapshots membership and the hidden flag for requested ids only.
// The caller has checked the cache entry and the result's workspace.
func (r *ResolveResult) piiScope(requested map[string]PIIReading) map[string]bool {
	scope := make(map[string]bool, len(requested))
	r.mu.RLock()
	defer r.mu.RUnlock()
	for name, id := range r.Projects {
		if _, ok := requested[id]; ok && id != "" {
			scope[id] = scope[id] || isReservedProjectName(name)
		}
	}
	return scope
}

// readPIISettings reads ids from the primary, with at most one read per id in
// flight across all callers. It returns the ids this caller could not wait
// for. Completed reads publish their success or failure to the shared store.
func (a *Authenticator) readPIISettings(ctx context.Context, ids []string) map[string]bool {
	failed := make(map[string]bool)
	if a.piiReader == nil || ctx.Err() != nil {
		for _, id := range ids {
			failed[id] = true
		}
		return failed
	}
	ctx, cancel := context.WithTimeout(ctx, piiReadTimeout)
	defer cancel()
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
		a.pii.noteFailure(ids, readAt)
		a.logPIIFailure("read", "project PII setting read failed", err)
	} else {
		a.pii.putReadings(ids, reads, readAt)
	}
	a.pii.finish(ids, f)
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
	ids := a.pii.active(a.now(), a.cfg.CacheTTL)
	if len(ids) == 0 {
		return
	}
	readAt := a.now()
	reads, err := a.piiReader.ReadProjectPIIRedactionIfIdle(ctx, ids)
	if err != nil {
		if ctx.Err() == nil {
			a.pii.noteFailure(ids, readAt)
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
	a.pii.putReadings(ids, reads, readAt)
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
	a.logger().Log(context.Background(), level, msg, "class", kind)
}
