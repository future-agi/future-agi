package models

import (
	"context"
	"errors"
	"sync"
	"time"
)

// WithStreamLimit bounds a call whose answer is streamed, so that a stream
// that still arrives is not cut. Until StreamStarted, timeout bounds the call
// as context.WithTimeout does. From then on it bounds each wait for more of the
// stream (StreamWait, StreamGot): only a provider that sends nothing for that
// long ends the context. What bounds the parent still bounds the whole call.
//
// The context ends with context.DeadlineExceeded, as one of WithTimeout does,
// so whoever reads its end sees the timeout it is and not a client that left.
// Its Deadline is the parent's: the time by which the call is surely over, not
// the time its limit would end it now (StreamStartDeadline).
//
// A stream whose reader reports no waits is ended timeout after its start.
func WithStreamLimit(parent context.Context, timeout time.Duration) (context.Context, context.CancelFunc) {
	l := &streamLimit{
		Context: parent,
		outer:   streamLimitOf(parent),
		timeout: timeout,
		done:    make(chan struct{}),
		until:   time.Now().Add(timeout),
	}
	l.mu.Lock()
	l.timer = time.AfterFunc(timeout, l.expire)
	l.mu.Unlock()
	if err := parent.Err(); err != nil {
		l.end(err)
	}
	stop := context.AfterFunc(parent, func() { l.end(parent.Err()) })
	// The standard context below l ends as l does, and every context made from
	// it ends with it.
	ctx, cancel := context.WithCancel(l)
	return ctx, func() {
		cancel()
		stop()
		l.end(context.Canceled)
	}
}

type streamLimitKey struct{}

type streamLimit struct {
	context.Context // the parent
	outer           *streamLimit
	timeout         time.Duration
	done            chan struct{}

	mu      sync.Mutex
	err     error
	timer   *time.Timer
	until   time.Time // when the limit ends the call, moved on by each wait
	started bool
	waits   int           // reads that wait for the provider now
	since   time.Time     // when the first of them began
	waited  time.Duration // how long the last read waited for nothing
	read    bool          // the stream's reader reports its waits
	resting bool          // the timer is off: nothing waits for the provider
}

func (l *streamLimit) Done() <-chan struct{} { return l.done }

func (l *streamLimit) Err() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.err
}

func (l *streamLimit) Value(key any) any {
	if _, ok := key.(streamLimitKey); ok {
		return l
	}
	return l.Context.Value(key)
}

func (l *streamLimit) end(err error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.endLocked(err)
}

func (l *streamLimit) endLocked(err error) {
	if l.err != nil {
		return
	}
	l.err = err
	l.timer.Stop()
	close(l.done)
}

// expire is the timer's: it ends the call when its time has passed, and else
// goes on for what is left of it, since each wait moves that time on.
func (l *streamLimit) expire() {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.err != nil {
		return
	}
	if l.started && l.read && l.waits == 0 {
		l.resting = true
		return
	}
	if left := time.Until(l.until); left > 0 {
		l.timer.Reset(left)
		return
	}
	l.endLocked(context.DeadlineExceeded)
}

// moveOnLocked gives the provider the whole timeout again.
func (l *streamLimit) moveOnLocked() {
	l.until = time.Now().Add(l.timeout)
	if l.resting && l.err == nil {
		l.resting = false
		l.timer.Reset(l.timeout)
	}
}

func streamLimitOf(ctx context.Context) *streamLimit {
	l, _ := ctx.Value(streamLimitKey{}).(*streamLimit)
	return l
}

// StreamStarted says that the answer of ctx's call has begun: from now on its
// WithStreamLimit bounds the waits for more of it. A ctx without one ignores it.
func StreamStarted(ctx context.Context) {
	l := streamLimitOf(ctx)
	if l == nil {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.started {
		l.started = true
		l.moveOnLocked()
	}
}

// StreamWait says that a read of ctx's stream begins to wait for the provider.
// From its StreamGot to the next StreamWait the provider owes nothing: the time
// a slow client takes is not the provider's. Both count for every limit that
// ctx is under.
func StreamWait(ctx context.Context) {
	for l := streamLimitOf(ctx); l != nil; l = l.outer {
		l.mu.Lock()
		if l.waits == 0 {
			l.since = time.Now()
		}
		l.waits++
		l.read = true
		if l.started {
			l.moveOnLocked()
		}
		l.mu.Unlock()
	}
}

// StreamGot ends the wait of a StreamWait; got says whether anything arrived.
func StreamGot(ctx context.Context, got bool) {
	for l := streamLimitOf(ctx); l != nil; l = l.outer {
		l.mu.Lock()
		l.waits--
		l.waited = 0
		if !got {
			l.waited = time.Since(l.since)
		}
		l.mu.Unlock()
	}
}

// StreamStartDeadline is the time by which ctx's stream has to start, and
// whether it has a WithStreamLimit and has not started yet.
func StreamStartDeadline(ctx context.Context) (time.Time, bool) {
	l := streamLimitOf(ctx)
	if l == nil {
		return time.Time{}, false
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.until, !l.started
}

// StreamCutWhileArriving reports whether a limit on the whole call ended ctx
// while its stream still arrived: the provider had not been silent for the time
// the gateway gives it (GatewayTimeout, else the stream's own limit). Such an
// end says nothing about the provider.
func StreamCutWhileArriving(ctx context.Context) bool {
	l := streamLimitOf(ctx)
	if l == nil || !errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return false
	}
	patience := l.timeout
	if own := GatewayTimeout(ctx); own > 0 {
		patience = min(patience, own)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	silence := l.waited
	if l.waits > 0 {
		silence = time.Since(l.since)
	}
	return l.started && l.read && silence < patience
}
