package main

import (
	"context"
	"log/slog"
	"regexp"
	"strings"
	"sync"
	"time"

	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
)

const (
	// spendPauseWait is the longest that a tool call waits to hear whether its
	// organization is paused.
	spendPauseWait = 100 * time.Millisecond
	// spendPauseRest is how long no other call waits after one that waited in vain or
	// a question that failed. A quick answer ends it.
	spendPauseRest = time.Minute
	// spendPauseAsks is how many questions are asked at once, each on a connection of its
	// own. The second one goes on while the first waits for a connection that is lost.
	spendPauseAsks = 2
	// spendPauseOrgs is the most organizations that one question is for.
	spendPauseOrgs = 500
	// spendPauseLimit ends a question. It is longer than that of a request's check: no
	// call waits for it, and a new connection to a slow Redis takes a few round trips.
	spendPauseLimit = 3 * time.Second
)

var spendPauseMonth = regexp.MustCompile(`^\d{4}-\d{2}$`)

// spendPauses knows which organizations the platform has paused. It asks for each
// call, and one question is for all organizations that wait for one. It goes on when the
// calls no longer wait for it, so that a slow Redis is still heard for the next ones.
type spendPauses struct {
	// read asks for the pauses of organizations, in their order.
	read func(ctx context.Context, orgIDs []string) []quotaplugin.TotalSpendPause
	now  func() time.Time

	mu        sync.Mutex
	open      map[string]chan struct{} // of each organization that is asked for, closed with the answer
	line      []string                 // the open ones that no question is under way for
	asking    int
	paused    map[string]lastPause // as last heard
	restUntil time.Time
}

type lastPause struct {
	month   string // a monthly limit ends with it
	payment bool   // unpaid invoice pause; does not auto-clear on month roll
	failed  error  // of the latest question, which came after that answer
}

func newSpendPauses(read func(context.Context, []string) []quotaplugin.TotalSpendPause, now func() time.Time) *spendPauses {
	return &spendPauses{read: read, now: now, open: map[string]chan struct{}{}, paused: map[string]lastPause{}}
}

// of reports whether orgID is paused, as far as is known after spendPauseWait. Without an
// answer by then that is what was heard before. A monthly limit's pause ends with its own
// UTC month, also while its key is still there; a payment pause does not. err says that
// the latest question failed.
func (s *spendPauses) of(ctx context.Context, orgID string) (paused bool, err error) {
	paused, _, err = s.ofWithReason(ctx, orgID)
	return paused, err
}

// ofWithReason is like of and additionally reports whether the pause is due to an
// unpaid invoice (pause:<org>:payment). A payment pause does not auto-clear on month roll.
func (s *spendPauses) ofWithReason(ctx context.Context, orgID string) (paused bool, payment bool, err error) {
	s.mu.Lock()
	rests := s.now().Before(s.restUntil)
	answered := s.open[orgID]
	if answered == nil {
		answered = make(chan struct{})
		s.open[orgID] = answered
		if s.line = append(s.line, orgID); s.asking < spendPauseAsks {
			s.asking++
			go s.ask()
		}
	}
	s.mu.Unlock()

	if !rests {
		wait := time.NewTimer(spendPauseWait)
		defer wait.Stop()
		select {
		case <-answered:
		case <-ctx.Done():
		case <-wait.C:
			s.mu.Lock()
			s.rest("no answer in time", orgID)
			s.mu.Unlock()
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	last, known := s.paused[orgID]
	if !known {
		return false, false, nil
	}
	if last.payment {
		return true, true, last.failed
	}
	// The platform deletes last month's key only when it closes the month. Model calls
	// go by the same rule (quota.isMonthlyPauseActive).
	if last.month < s.now().UTC().Format("2006-01") {
		return false, false, last.failed
	}
	return true, false, last.failed
}

// ask asks for the organizations in the line until there is none.
func (s *spendPauses) ask() {
	s.mu.Lock()
	defer s.mu.Unlock()
	defer func() { s.asking-- }()
	for len(s.line) > 0 {
		orgIDs := s.line[:min(len(s.line), spendPauseOrgs)]
		s.line = s.line[len(orgIDs):]
		s.mu.Unlock()
		ctx, cancel := context.WithTimeout(context.Background(), spendPauseLimit)
		began := time.Now()
		pauses := s.read(ctx, orgIDs)
		took := time.Since(began)
		cancel()
		s.mu.Lock()
		answered := false
		for i, orgID := range orgIDs {
			s.hear(orgID, pauses[i])
			answered = answered || pauses[i].Err == nil
			close(s.open[orgID])
			delete(s.open, orgID)
		}
		// A call may wait for two questions, the one under way and its own.
		if answered && took < spendPauseWait/2 {
			s.restUntil = time.Time{}
		}
	}
}

// hear keeps the answer for orgID. s.mu is held.
func (s *spendPauses) hear(orgID string, pause quotaplugin.TotalSpendPause) {
	last, known := s.paused[orgID]
	value := strings.TrimSpace(pause.Month)
	switch {
	case pause.Err != nil:
		if s.rest(pause.Err.Error(), orgID); known {
			last.failed = pause.Err
			s.paused[orgID] = last
		}
	case value == "" && !pause.Payment:
		delete(s.paused, orgID)
	default:
		month := ""
		switch {
		case value == "":
		case spendPauseMonth.MatchString(value):
			month = value
		default: // older versions of the platform did not write the month
			month = s.now().UTC().Format("2006-01")
		}
		s.paused[orgID] = lastPause{month: month, payment: pause.Payment}
	}
}

// rest lets the next calls go on without a wait. s.mu is held.
func (s *spendPauses) rest(reason, orgID string) {
	if now := s.now(); !now.Before(s.restUntil) {
		slog.Warn("mcp: spend pause not read; tool calls go by what was read before", "org_id", orgID, "error", reason)
		s.restUntil = now.Add(spendPauseRest)
	}
}
