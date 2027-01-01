package mcp

import (
	"context"
	"encoding/json"
	"math"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DefaultMaxProgressCeiling caps how long upstream notifications/progress may
// extend a single call when no larger explicit timeout was configured.
const DefaultMaxProgressCeiling = 15 * time.Minute

type deadlineExtenderKey struct{}

// WithDeadlineExtender returns ctx carrying fn, invoked whenever an active
// call extends its deadline (via progress notifications or long-call slots).
// The HTTP POST handler uses it to keep ResponseController.SetWriteDeadline
// ahead of the call for non-SSE callers.
func WithDeadlineExtender(ctx context.Context, fn func(time.Time)) context.Context {
	return context.WithValue(ctx, deadlineExtenderKey{}, fn)
}

func deadlineExtenderOf(ctx context.Context) func(time.Time) {
	fn, _ := ctx.Value(deadlineExtenderKey{}).(func(time.Time))
	return fn
}

func maxProgressDeadline(idle, explicitMax time.Duration) time.Duration {
	if explicitMax > 0 {
		return max(idle, explicitMax)
	}
	return max(idle, min(idle*3, DefaultMaxProgressCeiling))
}

// progressTracker wraps a models.WithStreamLimitGoOn context so valid upstream
// notifications/progress reset the call's inactivity limit up to a strict hard
// ceiling, without spawning a background watcher goroutine or leaking timers.
//
// When needsSlot is true (unset/default server timeout governed by longCalls),
// progress notifications received before the initial timeout record progress
// without acquiring a slow-call slot or extending past start+idle; the slot is
// requested only when models.WithStreamLimitGoOn invokes goOn at start+idle,
// which calls onSlotGranted if a slot is available.
type progressTracker struct {
	context.Context

	start       time.Time
	idle        time.Duration
	explicitMax time.Duration
	onExtend    func(time.Time)
	now         func() time.Time
	done        chan struct{}
	stopAfter   func() bool

	mu             sync.Mutex
	err            error
	ceiling        time.Duration
	hardTimer      *time.Timer
	slotGranted    bool
	hasProgress    bool
	lastProgress   float64
	lastMessage    string
	lastProgressAt time.Time
	closed         bool
}

func newProgressTracker(
	start time.Time,
	idle, explicitMax time.Duration,
	onExtend func(time.Time),
	needsSlot bool,
	now func() time.Time,
) *progressTracker {
	if now == nil {
		now = time.Now
	}
	return &progressTracker{
		start:       start,
		idle:        idle,
		explicitMax: explicitMax,
		ceiling:     maxProgressDeadline(idle, explicitMax),
		onExtend:    onExtend,
		now:         now,
		done:        make(chan struct{}),
		slotGranted: !needsSlot,
	}
}

func (t *progressTracker) attach(limited context.Context) {
	t.Context = limited
	t.stopAfter = context.AfterFunc(limited, func() {
		t.end(limited.Err())
	})
	if err := limited.Err(); err != nil {
		t.end(err)
	}
}

func (t *progressTracker) Done() <-chan struct{} { return t.done }

func (t *progressTracker) Err() error {
	if err := t.Context.Err(); err != nil {
		t.end(err)
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.err
}

func (t *progressTracker) end(err error) {
	t.mu.Lock()
	if t.err != nil {
		t.mu.Unlock()
		return
	}
	t.err = err
	if t.hardTimer != nil {
		t.hardTimer.Stop()
	}
	close(t.done)
	t.mu.Unlock()
}

func (t *progressTracker) stop() {
	if t.stopAfter != nil {
		t.stopAfter()
	}
	t.mu.Lock()
	t.closed = true
	if t.hardTimer != nil {
		t.hardTimer.Stop()
	}
	if t.err == nil {
		t.err = context.Canceled
		close(t.done)
	}
	t.mu.Unlock()
}

// onSlotGranted is invoked from WithStreamLimitGoOn's goOn callback at
// start+idle once a slow-call slot has been acquired. It enables subsequent
// progress extensions, raises the default hard ceiling to cover the slot grant,
// and returns the remaining extension to give WithStreamLimitGoOn.
func (t *progressTracker) onSlotGranted(more time.Duration) time.Duration {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.closed || t.err != nil || more <= 0 {
		return 0
	}
	t.slotGranted = true
	if t.explicitMax == 0 {
		base := t.idle + more
		t.ceiling = max(t.ceiling, min(base*3, DefaultMaxProgressCeiling))
	}
	now := t.now()
	hardDeadline := t.start.Add(t.ceiling)
	remHard := hardDeadline.Sub(now)
	if remHard <= 0 {
		return 0
	}
	grantUntil := t.start.Add(t.idle + more)
	if t.hasProgress && t.lastProgressAt.Add(t.idle).After(grantUntil) {
		grantUntil = t.lastProgressAt.Add(t.idle)
	}
	if grantUntil.After(hardDeadline) {
		grantUntil = hardDeadline
	}
	if t.hasProgress && t.hardTimer == nil {
		t.hardTimer = time.AfterFunc(remHard, func() {
			t.end(context.DeadlineExceeded)
		})
	}
	ext := grantUntil.Sub(now)
	if ext <= 0 {
		return 0
	}
	return ext
}

// Extend validates an upstream notifications/progress payload and, if it shows
// forward progress within the hard ceiling, resets the call's inactivity limit
// and advances the HTTP write deadline. When a slow-call slot is required and
// not yet granted (t < start+idle), forward progress is recorded without
// acquiring a slot or extending past start+idle.
func (t *progressTracker) Extend(params json.RawMessage) bool {
	var p struct {
		Progress *float64 `json:"progress"`
		Message  string   `json:"message"`
	}
	if json.Unmarshal(params, &p) != nil || p.Progress == nil || math.IsNaN(*p.Progress) || math.IsInf(*p.Progress, 0) {
		return false
	}
	progress := *p.Progress

	t.mu.Lock()
	if t.closed || t.err != nil {
		t.mu.Unlock()
		return false
	}
	if !t.advancesLocked(progress, p.Message) {
		t.mu.Unlock()
		return false
	}
	now := t.now()
	t.hasProgress = true
	t.lastProgress = progress
	t.lastMessage = p.Message
	t.lastProgressAt = now
	if !t.slotGranted {
		t.mu.Unlock()
		return true
	}
	hardDeadline := t.start.Add(t.ceiling)
	rem := hardDeadline.Sub(now)
	if rem <= 0 {
		t.mu.Unlock()
		return false
	}
	if t.hardTimer == nil {
		t.hardTimer = time.AfterFunc(rem, func() {
			t.end(context.DeadlineExceeded)
		})
	}
	nextDeadline := now.Add(t.idle)
	if nextDeadline.After(hardDeadline) {
		nextDeadline = hardDeadline
	}
	onExtend := t.onExtend
	t.mu.Unlock()

	if curUntil, ok := models.StreamStartDeadline(t.Context); !ok || now.Add(t.idle).After(curUntil) {
		models.StreamOpened(t.Context)
	}
	if onExtend != nil {
		onExtend(nextDeadline)
	}
	return true
}

func (t *progressTracker) advancesLocked(progress float64, msg string) bool {
	if !t.hasProgress {
		return true
	}
	if progress > t.lastProgress {
		return true
	}
	return progress == t.lastProgress && msg != "" && msg != t.lastMessage
}
