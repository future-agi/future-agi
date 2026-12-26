package tenant

import (
	"log/slog"
	"sync"
	"sync/atomic"
	"time"
)

// settingsState is what the store knows about the organizations it has no
// config of: whether they have none, or theirs is only not here yet. Keys and
// configs come from the control plane in two lists, and a call needs both.
type settingsState struct {
	// open is false once every organization without a config here is known to
	// have none, as on most gateways most of the time. Every call reads it.
	open atomic.Bool

	mu sync.RWMutex
	// endpoint and adminToken ask the control plane for one organization
	// (askSettings). An empty endpoint: nothing is awaited (AwaitSettings).
	endpoint   string
	adminToken string
	// hold, retryWait and answer are settingsHold, settingsRetryWait and
	// settingsAnswer. A test sets others before the first question.
	hold, retryWait, answer time.Duration
	// loadedFrom is when the last applied load began, and took how long it ran.
	loadedFrom time.Time
	took       time.Duration
	// unread are the organizations that the control plane has settings of, but
	// could not build, or this gateway could not read.
	unread map[string]struct{}
	// met are the organizations that a key brought here since the last load began.
	met map[string]time.Time
	// told are those the log has named since the last load. Before the first one it
	// says it once for all of them, under "".
	told map[string]struct{}
	// asks are the questions under way for one organization each, closed at
	// their end, and slots bounds how many run at a time.
	asks  map[string]chan struct{}
	slots chan struct{}
	// unpaged: the control plane did not answer for one organization alone, so
	// until the next load nobody asks it again.
	unpaged bool
	// wanted asks the periodic sync for a load before its next tick, and askedAt
	// is when it last began one for that.
	wanted  chan struct{}
	askedAt time.Time
}

// AwaitSettings makes SettingsReady wait for what the control plane at baseURL
// says. Call it before the first request and the first sync, on a gateway whose
// loads repeat. A store it is never called on has all it gets.
func (s *Store) AwaitSettings(baseURL, adminToken string) {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	st.endpoint, st.adminToken = baseURL+orgConfigsPath, adminToken
	st.hold, st.retryWait, st.answer = settingsHold, settingsRetryWait, settingsAnswer
	st.unread, st.told = map[string]struct{}{}, map[string]struct{}{}
	st.met = map[string]time.Time{}
	st.asks, st.slots = map[string]chan struct{}{}, make(chan struct{}, settingsQuestions)
	st.wanted = make(chan struct{}, 1)
	st.open.Store(true)
}

// SettingsReady reports whether this gateway knows the settings of orgID, for a
// call that needs them. "It has none" is known too, from an answer that was
// asked for after the organization was here. A config that is held counts until
// another one replaces it, however long the control plane is away. An empty
// orgID has no settings to wait for.
//
// For an organization that is new to a running gateway it asks for that one
// alone, and holds the call for settingsHold at most. The first load after a
// start holds no call: it can take long.
func (s *Store) SettingsReady(orgID string) bool {
	if s == nil || orgID == "" || !s.settings.open.Load() {
		return true
	}
	known, isNew := s.settingsOf(orgID)
	if isNew {
		timer := time.NewTimer(s.settings.hold)
		select {
		case <-s.askSettings(orgID):
		case <-timer.C:
		}
		timer.Stop()
		known, _ = s.settingsOf(orgID)
	}
	if !known {
		s.tellWaiting(orgID)
	}
	return known
}

// SettingsUnusable reports whether orgID waits because its saved settings cannot
// be built or read, so that no waiting helps.
func (s *Store) SettingsUnusable(orgID string) bool {
	s.settings.mu.RLock()
	defer s.settings.mu.RUnlock()
	_, unread := s.settings.unread[orgID]
	return unread
}

// settingsOf reports whether the settings of orgID are known, and if not,
// whether it is because the organization is newer than the last load.
func (s *Store) settingsOf(orgID string) (known, isNew bool) {
	s.mu.RLock()
	entry := s.configs[orgID]
	s.mu.RUnlock()
	if entry != nil && entry.present {
		return true, false
	}
	st := &s.settings
	st.mu.RLock()
	defer st.mu.RUnlock()
	if !st.open.Load() {
		return true, false
	}
	if _, unread := st.unread[orgID]; unread || !s.orgConfigsLoaded.Load() {
		return false, false
	}
	_, isNew = st.met[orgID]
	return !isNew, isNew
}

// tellWaiting logs, once until the next load, that calls of orgID are refused.
func (s *Store) tellWaiting(orgID string) {
	st := &s.settings
	line := orgID
	loaded := s.orgConfigsLoaded.Load()
	if !loaded {
		line = ""
	}
	st.mu.Lock()
	_, told := st.told[line]
	st.told[line] = struct{}{}
	_, unread := st.unread[orgID]
	st.mu.Unlock()
	switch {
	case told:
	case !loaded:
		slog.Warn("the settings of the organizations are not loaded yet, calls with their keys are answered 503 until they are")
	case unread:
		slog.Warn("the saved settings of an organization cannot be used: the control plane could not build them, or this gateway could not read them. Its calls are answered 503 until the settings are corrected and saved",
			"org_id", orgID)
	default:
		slog.Warn("the control plane has not said yet what settings a new organization has, its calls are answered 503 until it does",
			"org_id", orgID)
	}
}

// MeetOrg notes that a key brought orgID to this gateway, and since when the
// organization can have been there: a load that began before says nothing of it.
// An id that is not one of the control plane's (idBefore) has no settings there.
func (s *Store) MeetOrg(orgID string, since time.Time) {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	if _, ok := idBefore(orgID); ok && st.endpoint != "" && since.After(st.loadedFrom) {
		st.met[orgID] = since
		st.open.Store(true)
	}
}

// settingsLoaded notes an applied load that began at from. unread are the
// organizations it named without a readable config.
func (s *Store) settingsLoaded(from time.Time, unread map[string]struct{}) {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	st.loadedFrom, st.took, st.unread, st.unpaged = from, time.Since(from), unread, false
	clear(st.told)
	for orgID, met := range st.met {
		if !from.Before(met) {
			delete(st.met, orgID)
		}
	}
	st.openLocked()
}

// openLocked sets open after a load or an answer. Callers hold mu.
func (st *settingsState) openLocked() {
	st.open.Store(st.endpoint != "" && len(st.unread)+len(st.met) > 0)
}

// settingsWanted is ready when a call waits for a load (askSettings). nil, so
// never ready, on a store that awaits none.
func (s *Store) settingsWanted() <-chan struct{} {
	s.settings.mu.RLock()
	defer s.settings.mu.RUnlock()
	return s.settings.wanted
}

// takeEarlyLoad reports whether a load may begin before the next tick, and
// takes the turn. The last one, and the last try, have to be at least a twelfth
// of the interval ago, and so long that loads of many organizations do not
// follow each other.
func (s *Store) takeEarlyLoad(interval time.Duration) bool {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	pause := max(interval/12, 10*st.took)
	if time.Since(st.loadedFrom) < pause || time.Since(st.askedAt) < pause {
		return false
	}
	st.askedAt = time.Now()
	return true
}
