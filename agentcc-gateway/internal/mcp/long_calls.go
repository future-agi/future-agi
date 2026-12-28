package mcp

import (
	"context"
	"fmt"
	"strconv"
	"sync"
	"time"
)

// The time of a tool call when nobody set one: every call has defaultToolTimeout, and
// one with a place among the long calls goes on until longToolTimeout. That ends before
// the five minutes of server.write_timeout and of many proxies, so the caller gets the
// gateway's answer and not a broken connection.
const (
	defaultToolTimeout = 30 * time.Second
	longToolTimeout    = 290 * time.Second
)

// longCalls are the calls that take longer than defaultToolTimeout. A tool that makes a
// report needs minutes, and one that hangs takes them, with a place of
// server.max_in_flight for each of its calls. So only so many may, of one organization
// and in all, on this gateway.
type longCalls struct {
	all, ofOrg int

	mu      sync.Mutex
	running int
	orgs    map[string]int
}

func newLongCalls(all, ofOrg int) *longCalls {
	return &longCalls{all: all, ofOrg: ofOrg, orgs: map[string]int{}}
}

// enter takes a place for a call of org, or says why there is none.
func (l *longCalls) enter(org string) (leave func(), full string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	switch {
	case l.orgs[org] >= l.ofOrg:
		return nil, fmt.Sprintf("This gateway lets %s of an organization take longer at once", toolCalls(l.ofOrg))
	case l.running >= l.all:
		return nil, fmt.Sprintf("This gateway lets %s take longer at once", toolCalls(l.all))
	}
	l.running++
	l.orgs[org]++
	return func() {
		l.mu.Lock()
		defer l.mu.Unlock()
		l.running--
		if l.orgs[org]--; l.orgs[org] == 0 {
			delete(l.orgs, org)
		}
	}, ""
}

func toolCalls(n int) string {
	if n == 1 {
		return "one tool call"
	}
	return fmt.Sprintf("%d tool calls", n)
}

// callTimeout is a call that had no answer within its time. The server was told to
// stop, and need not do so.
type callTimeout struct {
	after time.Duration
	full  string // why it could not go on, or ""
	err   error
}

func (e *callTimeout) Error() string {
	text := fmt.Sprintf("the server gave no answer within %s. Its work may still be going on there", inWords(e.after))
	if e.full != "" {
		text += ". " + e.full
	}
	return text
}

func (e *callTimeout) Unwrap() []error { return []error{context.DeadlineExceeded, e.err} }

// inWords is d as a person says it, in seconds: "0.1 seconds", "290 seconds".
func inWords(d time.Duration) string {
	if d >= time.Second {
		d = d.Truncate(time.Second)
	} else {
		d = max(d.Truncate(100*time.Millisecond), 100*time.Millisecond)
	}
	if d == time.Second {
		return "1 second"
	}
	return strconv.FormatFloat(d.Seconds(), 'f', -1, 64) + " seconds"
}
