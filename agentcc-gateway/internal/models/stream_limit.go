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
// the time its limit would end it now (StreamStartDeadline). When the parent ends
// first, or at the same time, the end and its cause are the parent's.
//
// A stream whose reader reports no waits is ended timeout after its start.
func WithStreamLimit(parent context.Context, timeout time.Duration) (context.Context, context.CancelFunc) {
	return WithStreamLimitGoOn(parent, timeout, nil)
}

// WithStreamLimitGoOn is WithStreamLimit that asks goOn, once, when timeout has passed:
// the call goes on for the time it returns, and ends when that is 0. goOn does not run
// any more once the returned cancel has returned, and must not use the context.
func WithStreamLimitGoOn(parent context.Context, timeout time.Duration, goOn func() time.Duration) (context.Context, context.CancelFunc) {
	l := &streamLimit{
		goOn:    goOn,
		Context: parent,
		outer:   streamLimitOf(parent),
		timeout: timeout,
		done:    make(chan struct{}),
		settled: make(chan struct{}),
		until:   time.Now().Add(timeout),
	}
	l.mu.Lock()
	l.timer = time.AfterFunc(timeout, l.expire)
	l.mu.Unlock()
	stop := context.AfterFunc(parent, func() { l.end(parent.Err()) })
	_ = l.Err() // a parent that has ended already ends l now, before the call begins
	return l, func() {
		stop()
		l.end(context.Canceled)
	}
}

type streamLimitKey struct{}

type explicitTimeoutKey struct{}

// WithExplicitTimeout records an explicitly requested or per-model configured
// timeout (already clamped to server.max_request_timeout) on ctx so streaming
// provider calls honor it instead of truncating to a shorter default client
// timeout.
func WithExplicitTimeout(parent context.Context, d time.Duration) context.Context {
	if d <= 0 {
		return parent
	}
	return context.WithValue(parent, explicitTimeoutKey{}, d)
}

// ExplicitTimeout returns the explicit per-model or caller timeout recorded on
// ctx by WithExplicitTimeout, if any.
func ExplicitTimeout(ctx context.Context) (time.Duration, bool) {
	if ctx == nil {
		return 0, false
	}
	d, ok := ctx.Value(explicitTimeoutKey{}).(time.Duration)
	return d, ok && d > 0
}

type streamLimit struct {
	context.Context // the parent
	outer           *streamLimit
	timeout         time.Duration
	done            chan struct{}
	settled         chan struct{} // closed once the contexts made from it have ended too

	mu           sync.Mutex
	err          error
	onEnd        map[*func()]struct{} // AfterFunc's
	timer        *time.Timer
	until        time.Time // when the limit ends the call, moved on by each wait
	started      bool
	lastActivity time.Time     // time of the latest real StreamActivity (never updated by StreamWait)
	waits        int           // reads that wait for the provider now
	since        time.Time     // when the first of them began
	waited       time.Duration // how long the last read waited for nothing
	read         bool          // the stream's reader reports its waits
	resting      bool          // the timer is off: nothing waits for the provider
	paused       int           // streams that the gateway lets wait now (StreamPaused)
	pauseSince   time.Time     // start of the active pause interval (reset when until is reset while paused)
	timerDirty   bool          // timeout changed while paused; timer must be re-armed on resume
	cut          bool          // the time of the call ended while its stream waited so
	goOn         func() time.Duration
}

func (l *streamLimit) Done() <-chan struct{} { return l.done }

// Err ends l when its parent has ended and l has not been told yet (EndCause).
func (l *streamLimit) Err() error {
	if err := l.Context.Err(); err != nil {
		l.end(err)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.err
}

// EndCause is context.Cause for a request's context, or one made from it. A
// standard context that ends has ended all those made from it; a WithStreamLimit
// between them hears of it a moment later, unless it is asked. A relay whose
// write failed as the shutdown closed the connection asks within that moment.
func EndCause(ctx context.Context) error {
	streamLimitOf(ctx).settle()
	return context.Cause(ctx)
}

// settle ends the limits whose parent has ended, the outermost first, and the
// contexts made from them.
func (l *streamLimit) settle() {
	if l == nil {
		return
	}
	l.outer.settle()
	if l.Err() != nil {
		<-l.settled
	}
}

// AfterFunc is what the standard contexts made from l use to end with it: f runs
// before end returns, so they never end later than l.
func (l *streamLimit) AfterFunc(f func()) (stop func() bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.err != nil {
		go f() // the caller holds a lock that f takes
		return func() bool { return false }
	}
	if l.onEnd == nil {
		l.onEnd = map[*func()]struct{}{}
	}
	l.onEnd[&f] = struct{}{}
	return func() bool {
		l.mu.Lock()
		defer l.mu.Unlock()
		_, waiting := l.onEnd[&f]
		delete(l.onEnd, &f)
		return waiting
	}
}

func (l *streamLimit) Value(key any) any {
	if _, ok := key.(streamLimitKey); ok {
		return l
	}
	return l.Context.Value(key)
}

func (l *streamLimit) end(err error) {
	l.mu.Lock()
	if l.err != nil {
		l.mu.Unlock()
		return
	}
	l.err = err
	l.timer.Stop()
	close(l.done)
	onEnd := l.onEnd
	l.onEnd = nil
	l.mu.Unlock()
	for f := range onEnd {
		(*f)()
	}
	close(l.settled)
}

// expire is the timer's: it ends the call when its time has passed, and else
// goes on for what is left of it, since each wait moves that time on.
func (l *streamLimit) expire() {
	if l.timeIsUp() {
		l.end(context.DeadlineExceeded)
	}
}

func (l *streamLimit) timeIsUp() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.err != nil {
		return false
	}
	if l.paused > 0 || l.started && l.read && l.waits == 0 {
		l.resting = true
		return false
	}
	if left := time.Until(l.until); left > 0 {
		l.timer.Reset(left)
		return false
	}
	// The parent's time is up too: its end says whose limit it was.
	if deadline, ok := l.Context.Deadline(); ok && !deadline.After(l.until) {
		return false
	}
	if l.goOn != nil {
		more := l.goOn()
		l.goOn = nil
		if more > 0 {
			l.until = l.until.Add(more)
			l.timer.Reset(time.Until(l.until))
			return false
		}
	}
	return true
}

// moveOnLocked gives the provider the whole timeout again.
func (l *streamLimit) moveOnLocked() {
	now := time.Now()
	l.until = now.Add(l.timeout)
	if l.paused > 0 {
		l.pauseSince = now
		return
	}
	if l.resting && l.err == nil {
		l.resting = false
		l.timerDirty = false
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
	if ctx == nil || ctx.Err() != nil {
		return
	}
	l := streamLimitOf(ctx)
	if l == nil {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.err == nil && !l.started {
		l.started = true
		l.moveOnLocked()
	}
}

// StreamHasStarted reports whether ctx is under a WithStreamLimit whose answer
// has begun (StreamStarted).
func StreamHasStarted(ctx context.Context) bool {
	if ctx == nil {
		return false
	}
	l := streamLimitOf(ctx)
	if l == nil {
		return false
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.started
}

// StreamActivity records real non-keepalive model activity (such as
// extended-thinking deltas) and extends the idle deadline of every started
// WithStreamLimit on ctx. It never bypasses unstarted start deadlines or parent
// hard ceilings, and keepalive reads (StreamWait) never update lastActivity.
func StreamActivity(ctx context.Context) {
	if ctx == nil || ctx.Err() != nil {
		return
	}
	now := time.Now()
	for l := streamLimitOf(ctx); l != nil; l = l.outer {
		l.mu.Lock()
		if l.err == nil && l.started {
			l.lastActivity = now
			l.moveOnLocked()
		}
		l.mu.Unlock()
	}
}

// StreamLastActivity reports the timestamp of the most recent non-keepalive
// StreamActivity on ctx's started WithStreamLimit, if any.
func StreamLastActivity(ctx context.Context) (time.Time, bool) {
	if ctx == nil {
		return time.Time{}, false
	}
	l := streamLimitOf(ctx)
	if l == nil {
		return time.Time{}, false
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.started || l.lastActivity.IsZero() {
		return time.Time{}, false
	}
	return l.lastActivity, true
}

// StreamLimitTimeout returns the silence timeout of ctx's innermost
// WithStreamLimit, or 0 if ctx has none.
func StreamLimitTimeout(ctx context.Context) time.Duration {
	if ctx == nil {
		return 0
	}
	l := streamLimitOf(ctx)
	if l == nil {
		return 0
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.timeout
}

// StreamSetTimeout updates the silence timeout of ctx's innermost
// WithStreamLimit when it has not ended, resetting its deadline to now+d.
// Parent hard deadlines (such as server.max_request_timeout or caller
// x-agentcc-timeout) are unaffected.
func StreamSetTimeout(ctx context.Context, d time.Duration) {
	if ctx == nil || d <= 0 {
		return
	}
	l := streamLimitOf(ctx)
	if l == nil {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.err != nil {
		return
	}
	now := time.Now()
	l.timeout = d
	l.until = now.Add(d)
	if l.paused > 0 {
		l.pauseSince = now
		l.timerDirty = true
		return
	}
	if !l.resting {
		l.timerDirty = false
		l.timer.Reset(d)
	}
}

// StreamOpened says that ctx's call was answered with a stream that has not begun
// yet: its limit gives the whole timeout again for that, once.
func StreamOpened(ctx context.Context) {
	l := streamLimitOf(ctx)
	if l == nil {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.started {
		l.moveOnLocked()
	}
}

// StreamAgain says that ctx's call asks a provider once more, before its caller got
// anything. When the answer before had begun and broke off, the new one has the
// whole timeout for its own beginning; else what is left of it.
func StreamAgain(ctx context.Context) {
	l := streamLimitOf(ctx)
	if l == nil {
		return
	}
	for o := l; o != nil; o = o.outer {
		o.mu.Lock()
		o.cut = false
		o.mu.Unlock()
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	l.lastActivity = time.Time{}
	if l.started {
		l.started = false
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

// StreamPaused says that the gateway lets ctx's stream wait, for memory. That time does not
// count for the limits that ctx is under. goOn ends the wait.
func StreamPaused(ctx context.Context) (goOn func()) {
	from := time.Now()
	for l := streamLimitOf(ctx); l != nil; l = l.outer {
		l.mu.Lock()
		if l.paused == 0 {
			l.pauseSince = from
		}
		l.paused++
		l.mu.Unlock()
	}
	var once sync.Once
	return func() {
		once.Do(func() {
			now := time.Now()
			cut := ctx.Err() == context.DeadlineExceeded
			for l := streamLimitOf(ctx); l != nil; l = l.outer {
				l.mu.Lock()
				if l.paused > 0 {
					l.paused--
				}
				l.cut = cut
				if l.paused == 0 {
					if added := now.Sub(l.pauseSince); added > 0 {
						l.until = l.until.Add(added)
					}
					if l.err == nil && (l.resting || l.timerDirty) {
						l.resting = false
						l.timerDirty = false
						l.timer.Reset(max(0, l.until.Sub(now)))
					}
				}
				l.mu.Unlock()
			}
		})
	}
}

// StreamIsPaused reports whether the gateway lets ctx's stream wait (StreamPaused), or did
// when the time of the call ended.
func StreamIsPaused(ctx context.Context) bool {
	l := streamLimitOf(ctx)
	if l == nil {
		return false
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.paused > 0 || l.cut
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

// StreamTimeLeft is how long ctx's stream may still wait for its provider before a limit
// ends the call, and whether it has one: the time by which the whole call is over, and each
// WithStreamLimit that ctx is under.
func StreamTimeLeft(ctx context.Context) (left time.Duration, limited bool) {
	if deadline, ok := ctx.Deadline(); ok {
		left, limited = time.Until(deadline), true
	}
	for l := streamLimitOf(ctx); l != nil; l = l.outer {
		l.mu.Lock()
		own := time.Until(l.until)
		if l.started && l.read && l.waits == 0 {
			own = l.timeout // the next wait has the whole of it
		}
		l.mu.Unlock()
		if !limited || own < left {
			left, limited = own, true
		}
	}
	return left, limited
}

// StreamCutWhileArriving reports whether a limit on the whole call ended ctx
// while its stream still arrived: the provider had not been silent for the time
// the gateway gives it (GatewayTimeout, else the stream's own limit), or the
// gateway let the stream wait. Such an end says nothing about the provider.
func StreamCutWhileArriving(ctx context.Context) bool {
	l := streamLimitOf(ctx)
	if l == nil || !errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return false
	}
	own := GatewayTimeout(ctx)
	l.mu.Lock()
	defer l.mu.Unlock()
	patience := l.timeout
	if own > 0 {
		patience = min(patience, own)
	}
	silence := l.waited
	if l.waits > 0 {
		silence = time.Since(l.since)
	}
	return l.paused > 0 || l.cut || l.started && l.read && silence < patience
}
