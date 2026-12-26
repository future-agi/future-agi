package tenant

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"slices"
	"time"
)

// Variables so tests can shorten them.
var (
	// settingsHold is how long a call waits for the settings of an organization
	// that is new to a running gateway. The question takes a few hundredths of
	// a second; the rest is for a control plane that restarts or is busy.
	settingsHold = 2 * time.Second
	// settingsRetryWait is the wait before a question that failed in passing is
	// put again. It doubles each time, within settingsHold.
	settingsRetryWait = 250 * time.Millisecond
	// settingsAnswer bounds one question. It is a little over settingsHold: a later
	// answer still serves the next call, and a control plane that never answers
	// does not keep the others from asking.
	settingsAnswer = 3 * time.Second
)

// settingsQuestions is the most questions for one organization that run at a
// time, whatever number of organizations is new.
const settingsQuestions = 4

var errNotOfOne = errors.New("the answer holds other organizations")

// askSettings asks the control plane for the settings of orgID alone, unless
// that question is under way, and returns a channel that is closed at its end.
// It does not depend on the call that asked first: others wait for it too.
func (s *Store) askSettings(orgID string) <-chan struct{} {
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	if done, asking := st.asks[orgID]; asking {
		return done
	}
	done := make(chan struct{})
	if _, unread := st.unread[orgID]; unread {
		// Answered: it has settings that cannot be used. Nobody asks again before
		// the next load.
		close(done)
		return done
	}
	if _, isNew := st.met[orgID]; !isNew || st.unpaged {
		if isNew {
			st.wantLoad()
		}
		close(done)
		return done
	}
	st.asks[orgID] = done
	go func() {
		s.fetchSettings(orgID)
		st.mu.Lock()
		delete(st.asks, orgID)
		st.mu.Unlock()
		close(done)
	}()
	return done
}

// wantLoad asks the periodic sync for a load before its next tick.
func (st *settingsState) wantLoad() {
	select {
	case st.wanted <- struct{}{}:
	default:
	}
}

// fetchSettings puts the question of askSettings. A failure leaves the
// organization as new as it was, and the next call asks again.
func (s *Store) fetchSettings(orgID string) {
	st := &s.settings
	start := time.Now()
	timer := time.NewTimer(settingsHold)
	defer timer.Stop()
	select {
	case st.slots <- struct{}{}:
		defer func() { <-st.slots }()
	case <-timer.C:
		return
	}
	// One organization has a page of its own: the first one after the id before it.
	afterID, _ := idBefore(orgID)
	for wait := settingsRetryWait; ; wait *= 2 {
		fetchedAt := s.Generation()
		ctx, cancel := context.WithTimeout(context.Background(), settingsAnswer)
		page, _, err := fetchOrgConfigPage(ctx, st.endpoint, st.adminToken, afterID, 1)
		cancel()
		if err == nil {
			if page.isOf(orgID) {
				s.takeSettings(orgID, page, fetchedAt)
				return
			}
			err = errNotOfOne
		}
		if errors.Is(err, errNotOfOne) || errors.Is(err, errPageTooLarge) || errors.Is(err, errBadQuestion) {
			// A control plane that does not know after_id sends every organization,
			// and an older one still may refuse the question: a load does then. Any
			// other failure says nothing about the control plane, and passes.
			slog.Info("the control plane does not answer for one organization alone, loading all of them", "error", err)
			st.mu.Lock()
			st.unpaged = true
			st.wantLoad()
			st.mu.Unlock()
			return
		}
		if time.Since(start)+wait > settingsHold {
			slog.Debug("the settings of a new organization could not be fetched", "org_id", orgID, "error", err)
			return
		}
		time.Sleep(wait)
	}
}

// isOf reports whether the page answers the question for orgID alone: it holds
// that organization, or the next one that has a config, or none. Every other
// answer says nothing about orgID.
func (p *orgConfigPage) isOf(orgID string) bool {
	ids := slices.Clone(p.UnbuiltOrgIDs)
	for id := range p.Result {
		ids = append(ids, id)
	}
	if len(ids) == 0 {
		return true
	}
	_, ok := idBefore(ids[0])
	return len(ids) == 1 && ok && ids[0] >= orgID
}

// takeSettings applies the answer of fetchSettings, which was asked for after
// push number fetchedAt. An answer without orgID says that it has no settings.
func (s *Store) takeSettings(orgID string, page *orgConfigPage, fetchedAt uint64) {
	unread := slices.Contains(page.UnbuiltOrgIDs, orgID)
	if raw, sent := page.Result[orgID]; sent {
		var cfg OrgConfig
		if err := json.Unmarshal(raw, &cfg); err != nil {
			slog.Warn("control plane sync: failed to parse the config of a new org", "org_id", orgID, "error", err)
			unread = true
		} else if err := s.addFetched(orgID, &cfg, fetchedAt); err != nil {
			slog.Warn("control plane sync: failed to store the config of a new org", "org_id", orgID, "error", err)
			return
		}
	}
	st := &s.settings
	st.mu.Lock()
	defer st.mu.Unlock()
	if unread {
		// It stays among the new ones too: a load that began before it was here
		// ends without naming it.
		st.unread[orgID] = struct{}{}
	} else {
		delete(st.met, orgID)
	}
	st.openLocked()
}

// idBefore is the id one below id, for after_id, or "" when there is none
// below. The control plane's ids are UUIDs, and it writes them in lower case;
// ok is false for any other id.
func idBefore(id string) (before string, ok bool) {
	if len(id) != 36 {
		return "", false
	}
	b := []byte(id)
	borrow := true
	for i := len(b) - 1; i >= 0; i-- {
		switch c := b[i]; {
		case i == 8 || i == 13 || i == 18 || i == 23:
			if c != '-' {
				return "", false
			}
		case (c < '0' || c > '9') && (c < 'a' || c > 'f'):
			return "", false
		case !borrow:
		case c == '0':
			b[i] = 'f'
		case c == 'a':
			b[i], borrow = '9', false
		default:
			b[i], borrow = c-1, false
		}
	}
	if borrow {
		return "", true
	}
	return string(b), true
}
