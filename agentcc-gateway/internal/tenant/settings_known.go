package tenant

import (
	"log/slog"
	"sync"
	"time"
)

// settingsState is what the store knows about the organizations it has no
// config of: whether they have none, or theirs is only not here yet. Keys and
// configs come from the control plane in two lists, and a call needs both.
type settingsState struct {
	mu sync.RWMutex
	// awaited: the configs come from the control plane, so an organization
	// without one is known only once a load has said so (AwaitSettings).
	awaited bool
	// repeated: loads go on after the first one.
	repeated bool
	// loadedFrom is when the last applied load began, and took how long it ran.
	loadedFrom time.Time
	took       time.Duration
	// unread are the organizations that load named without a config this
	// gateway could read.
	unread map[string]struct{}
	// met are the organizations that a key brought here after the last load began,
	// and since when they can have been there (MeetOrg).
	met map[string]time.Time
	// told are those the log has named since the last load. Before the first one it
	// says it once for all of them, under "".
	told map[string]struct{}
	// wanted asks the periodic sync for a load before its next tick, and askedAt
	// is when it last began one for that.
	wanted  chan struct{}
	askedAt time.Time
}

// AwaitSettings makes SettingsKnown wait for the control plane's loads.
// repeated says that they go on after the first one. Call it before the first
// request and the first sync. A store it is never called on has all it gets.
func (s *Store) AwaitSettings(repeated bool) {
	s.settings.mu.Lock()
	defer s.settings.mu.Unlock()
	s.settings.awaited, s.settings.repeated = true, repeated
	s.settings.met = map[string]time.Time{}
	s.settings.told = map[string]struct{}{}
	s.settings.wanted = make(chan struct{}, 1)
}

// SettingsKnown reports whether this gateway knows the settings of orgID. "It
// has none" is known too, from a load that began after the organization was
// here. A config that is held counts until another one replaces it, however long
// the control plane is away. An empty orgID has no settings to wait for.
func (s *Store) SettingsKnown(orgID string) bool {
	if s == nil || orgID == "" {
		return true
	}
	s.mu.RLock()
	entry := s.configs[orgID]
	s.mu.RUnlock()
	if entry != nil && entry.present {
		return true
	}
	st := &s.settings
	st.mu.RLock()
	awaited := st.awaited
	_, unread := st.unread[orgID]
	met, isNew := st.met[orgID]
	early := isNew && st.loadedFrom.Before(met)
	loaded, line := s.orgConfigsLoaded.Load(), orgID
	if !loaded {
		line = ""
	}
	_, told := st.told[line]
	st.mu.RUnlock()
	if !awaited || (loaded && !unread && !early) {
		return true
	}
	if early {
		select {
		case st.wanted <- struct{}{}:
		default:
		}
	}
	if !told {
		st.mu.Lock()
		_, told = st.told[line]
		st.told[line] = struct{}{}
		st.mu.Unlock()
		switch {
		case told:
		case !loaded:
			slog.Warn("the settings of the organizations are not loaded yet, calls with their keys are answered 503 until they are")
		default:
			slog.Warn("the settings of an organization are not loaded, its calls are answered 503 until they are",
				"org_id", orgID, "unreadable", unread)
		}
	}
	return false
}

// MeetOrg notes that a key brought orgID to this gateway, and since when the
// organization can have been there: a load that began before says nothing of it.
func (s *Store) MeetOrg(orgID string, since time.Time) {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	if st.awaited && st.repeated && since.After(st.loadedFrom) {
		st.met[orgID] = since
	}
}

// settingsLoaded notes an applied load that began at from. unread are the
// organizations it named without a readable config.
func (s *Store) settingsLoaded(from time.Time, unread map[string]struct{}) {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	st.loadedFrom, st.took, st.unread = from, time.Since(from), unread
	clear(st.told)
	for orgID, met := range st.met {
		if !from.Before(met) {
			delete(st.met, orgID)
		}
	}
}

// settingsWanted is ready when a call waits for a load (SettingsKnown). nil,
// so never ready, on a store that awaits none.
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
