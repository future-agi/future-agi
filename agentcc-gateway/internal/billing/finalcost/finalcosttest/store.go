// Package finalcosttest has a finalcost.Store and a finalcost.Marks for tests.
package finalcosttest

import (
	"context"
	"encoding/json"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
)

// Store is a finalcost.Store in memory.
type Store struct {
	// Fail, when set, returns the error of an operation that does nothing, and Lose of
	// one that is done but whose answer is lost. op is save, claim, update or end.
	Fail, Lose func(op string) error

	mu     sync.Mutex
	calls  map[string]*waiting
	order  []string
	claims int
}

type waiting struct {
	rec   finalcost.Record
	due   time.Time
	token string
}

var _ finalcost.Store = (*Store)(nil)

// Waiting are the calls that wait, in the order in which they were saved.
func (s *Store) Waiting() (recs []finalcost.Record) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, id := range s.order {
		if c := s.calls[id]; c != nil {
			recs = append(recs, c.rec)
		}
	}
	return recs
}

func (s *Store) do(op string, f func() error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.Fail != nil {
		if err := s.Fail(op); err != nil {
			return err
		}
	}
	if err := f(); err != nil {
		return err
	}
	if s.Lose != nil {
		return s.Lose(op)
	}
	return nil
}

func (s *Store) Save(_ context.Context, rec finalcost.Record, due time.Time, limits finalcost.Limits) error {
	return s.do("save", func() error {
		if s.calls == nil {
			s.calls = map[string]*waiting{}
		}
		own := 0
		for _, c := range s.calls {
			if c.rec.OrgID == rec.OrgID {
				own++
			}
		}
		if own >= limits.PendingPerOrg {
			return finalcost.ErrOrgFull
		}
		if len(s.calls) >= limits.Pending {
			return finalcost.ErrFull
		}
		s.calls[rec.HoldID], s.order = &waiting{rec: rec, due: due}, append(s.order, rec.HoldID)
		return nil
	})
}

func (s *Store) Claim(_ context.Context, now, leaseEnd time.Time) (claim *finalcost.Claim, err error) {
	err = s.do("claim", func() error {
		for _, id := range s.order {
			if c := s.calls[id]; c != nil && !c.due.After(now) {
				s.claims++
				c.token, c.due = strconv.Itoa(s.claims), leaseEnd
				claim = &finalcost.Claim{Record: c.rec, Token: c.token}
				return nil
			}
		}
		return nil
	})
	return claim, err
}

func (s *Store) Update(_ context.Context, c *finalcost.Claim, due time.Time) error {
	return s.do("update", func() error {
		w := s.calls[c.HoldID]
		if w == nil || w.token != c.Token {
			return finalcost.ErrLost
		}
		w.rec, w.due = c.Record, due
		return nil
	})
}

func (s *Store) Pause(context.Context, string, time.Time) error { return nil }

func (s *Store) End(_ context.Context, c *finalcost.Claim) error {
	return s.do("end", func() error {
		if w := s.calls[c.HoldID]; w == nil || w.token != c.Token {
			return finalcost.ErrLost
		}
		delete(s.calls, c.HoldID)
		return nil
	})
}

// Marks is a finalcost.Marks in memory.
type Marks struct {
	// Before, when set, runs before each Put. Its error is that of a Put that does nothing.
	Before func(finalcost.Mark) error

	mu    sync.Mutex
	calls map[string]finalcost.Mark
	puts  int
}

var _ finalcost.Marks = (*Marks)(nil)

// Put implements finalcost.Marks.
func (s *Marks) Put(_ context.Context, m finalcost.Mark) error {
	if s.Before != nil {
		if err := s.Before(m); err != nil {
			return err
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.puts++
	if s.calls == nil {
		s.calls = map[string]finalcost.Mark{}
	}
	if s.calls[m.HoldID].Number < m.Number {
		s.calls[m.HoldID] = m
	}
	return nil
}

// Of is the mark of a call and its record. ok is false when it has none.
func (s *Marks) Of(hold string) (m finalcost.Mark, rec finalcost.Record, ok bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	m, ok = s.calls[hold]
	_ = json.Unmarshal(m.Record, &rec)
	return m, rec, ok
}

// Puts is how many marks were written.
func (s *Marks) Puts() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.puts
}

// Drop ends the mark of a call, as its settlement does.
func (s *Marks) Drop(hold string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.calls, hold)
}

// Claim implements finalcost.Marks.
func (s *Marks) Claim(_ context.Context, now, _ time.Time) (*finalcost.Claim, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, m := range s.calls {
		if !m.Due.After(now) {
			c := &finalcost.Claim{}
			return c, json.Unmarshal(m.Record, &c.Record)
		}
	}
	return nil, nil
}

// End implements finalcost.Marks.
func (s *Marks) End(_ context.Context, c *finalcost.Claim) error {
	s.Drop(c.HoldID)
	return nil
}
