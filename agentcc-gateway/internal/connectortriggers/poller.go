package connectortriggers

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"
)

const (
	defaultPollInterval          = 30 * time.Second
	defaultPollMaxBackoff        = 15 * time.Minute
	defaultPollConcurrency       = 8
	defaultPollTick              = 1 * time.Second
	defaultTargetRefreshInterval = 60 * time.Second
)

// PollCursor tracks the durable checkpoint and backoff state for one poll target.
type PollCursor struct {
	Cursor              string    `json:"cursor"`
	UpdatedAt           time.Time `json:"updatedAt"`
	ConsecutiveFailures int       `json:"consecutiveFailures,omitempty"`
	NextPollAt          time.Time `json:"nextPollAt,omitempty"`
	LastError           string    `json:"lastError,omitempty"`
}

// PollTarget identifies one active delivery="poll" trigger endpoint to poll.
type PollTarget struct {
	Endpoint     Endpoint
	Delivery     string
	CursorKey    string
	PollInterval time.Duration
	Metadata     map[string]string
}

func (t PollTarget) cursorKey() string {
	if t.CursorKey != "" {
		return t.CursorKey
	}
	return t.Endpoint.ID
}

// PollBatch is the normalized result of one upstream poll cycle.
type PollBatch struct {
	Events     []VerifiedEvent
	NextCursor string
	Seeded     bool
	Reseeded   bool
}

// PollError classifies upstream poll failures for backoff and cursor retention.
// Message/Code must never contain credentials or raw secret tokens.
type PollError struct {
	Code       string
	StatusCode int
	Retryable  bool
	RetryAfter time.Duration
}

func (e *PollError) Error() string {
	if e.StatusCode > 0 {
		return fmt.Sprintf("%s (http %d)", e.Code, e.StatusCode)
	}
	return e.Code
}

// PollAdapter polls one upstream vendor API for new trigger events since cursor.
type PollAdapter interface {
	Poll(ctx context.Context, target PollTarget, cursor string) (PollBatch, error)
}

// PollTargetSource enumerates active poll targets across tenants.
type PollTargetSource interface {
	PollTargets(ctx context.Context) ([]PollTarget, error)
}

// PollControlPlane is an optional interface implemented by trigger control planes
// that supply poll targets and OAuth access tokens for poll-delivery connectors.
type PollControlPlane interface {
	PollTargetSource
	GmailTokenSource
}

// PollResult summarizes one PollOnce execution.
type PollResult struct {
	Accepted       int
	Duplicates     int
	Seeded         bool
	Reseeded       bool
	NextCursor     string
	SkippedNotDue  bool
	SkippedUnbound bool
}

// PollBackoff computes bounded exponential backoff for consecutive poll failures.
func PollBackoff(failures int, base, maxBackoff time.Duration) time.Duration {
	if base <= 0 {
		base = defaultPollInterval
	}
	if maxBackoff <= 0 {
		maxBackoff = defaultPollMaxBackoff
	}
	if failures <= 1 {
		if base > maxBackoff {
			return maxBackoff
		}
		return base
	}
	d := base
	for i := 1; i < failures && d < maxBackoff; i++ {
		if d > maxBackoff/2 {
			return maxBackoff
		}
		d *= 2
	}
	if d > maxBackoff {
		return maxBackoff
	}
	return d
}

// Poller executes delivery="poll" triggers, persists durable cursors, applies
// bounded backoff on upstream errors, and dispatches verified events into Service.Accept.
type Poller struct {
	Service               *Service
	Adapters              map[string]PollAdapter
	Targets               PollTargetSource
	Interval              time.Duration
	MaxBackoff            time.Duration
	MaxConcurrency        int
	TickInterval          time.Duration
	TargetRefreshInterval time.Duration
	Now                   func() time.Time
}

func (p *Poller) now() time.Time {
	if p != nil && p.Now != nil {
		return p.Now().UTC()
	}
	if p != nil && p.Service != nil {
		return p.Service.now()
	}
	return time.Now().UTC()
}

func (p *Poller) interval(target PollTarget) time.Duration {
	if target.PollInterval > 0 {
		return target.PollInterval
	}
	if p != nil && p.Interval > 0 {
		return p.Interval
	}
	return defaultPollInterval
}

func (p *Poller) maxBackoff() time.Duration {
	if p != nil && p.MaxBackoff > 0 {
		return p.MaxBackoff
	}
	return defaultPollMaxBackoff
}

func (p *Poller) targetRefreshInterval() time.Duration {
	if p != nil && p.TargetRefreshInterval > 0 {
		return p.TargetRefreshInterval
	}
	return defaultTargetRefreshInterval
}

func hasActivePollSubscription(state *State, ep Endpoint) bool {
	if state == nil {
		return false
	}
	if bound, ok := state.Endpoints[ep.ID]; !ok || bound != ep {
		return false
	}
	for _, r := range state.Subscriptions {
		if r.DTO.Enabled && r.Binding.Active && r.Binding.Endpoint == ep {
			return true
		}
	}
	return false
}

func (p *Poller) recordPollFailure(ctx context.Context, target PollTarget, cursorKey string, cur PollCursor, now time.Time, baseInterval time.Duration, err error) {
	failures := cur.ConsecutiveFailures + 1
	wait := PollBackoff(failures, baseInterval, p.maxBackoff())
	var pe *PollError
	if errors.As(err, &pe) && pe.RetryAfter > wait {
		wait = pe.RetryAfter
		if wait > p.maxBackoff() {
			wait = p.maxBackoff()
		}
	}
	nextState := PollCursor{
		Cursor:              cur.Cursor, // Preserve last known good cursor on failure.
		UpdatedAt:           now,
		ConsecutiveFailures: failures,
		NextPollAt:          now.Add(wait),
		LastError:           sanitizePollErrorCode(err),
	}
	_ = p.Service.SetPollCursor(ctx, target.Endpoint.Org, cursorKey, nextState)
}

func (p *Poller) adapterFor(target PollTarget) (PollAdapter, bool) {
	if p == nil || len(p.Adapters) == 0 {
		return nil, false
	}
	keys := []string{
		target.Endpoint.ProviderID + "/" + target.Endpoint.Event,
		target.Endpoint.ConnectorID + "/" + target.Endpoint.Event,
		target.Endpoint.ProviderID,
		target.Endpoint.ConnectorID,
	}
	for _, k := range keys {
		if a, ok := p.Adapters[k]; ok && a != nil {
			return a, true
		}
	}
	return nil, false
}

func sanitizePollErrorCode(err error) string {
	var pe *PollError
	if errors.As(err, &pe) && pe.Code != "" {
		return pe.Code
	}
	var te *Error
	if errors.As(err, &te) && te.Code != "" {
		return te.Code
	}
	return "poll_failed"
}

// PollOnce runs one poll cycle for target, honoring backoff/cadence unless force is true.
func (p *Poller) PollOnce(ctx context.Context, target PollTarget) (PollResult, error) {
	return p.pollTarget(ctx, target, false)
}

// ForcePollOnce immediately polls target regardless of NextPollAt (for push-accelerated sync).
func (p *Poller) ForcePollOnce(ctx context.Context, target PollTarget) (PollResult, error) {
	return p.pollTarget(ctx, target, true)
}

func (p *Poller) pollTarget(ctx context.Context, target PollTarget, force bool) (PollResult, error) {
	if p == nil || p.Service == nil {
		return PollResult{}, unavailable
	}
	if strings.ToLower(strings.TrimSpace(target.Delivery)) != "poll" {
		return PollResult{}, &Error{400, "poll_delivery_required"}
	}
	cursorKey := target.cursorKey()
	if !validID(target.Endpoint.Org) || !validID(target.Endpoint.ID) || !validID(cursorKey) || !validID(target.Endpoint.Event) {
		return PollResult{}, &Error{400, "poll_target_invalid"}
	}
	adapter, ok := p.adapterFor(target)
	if !ok {
		return PollResult{}, &Error{501, "poll_adapter_unavailable"}
	}

	now := p.now()
	state, err := p.Service.Snapshot(ctx, target.Endpoint.Org)
	if err != nil {
		return PollResult{}, err
	}
	cur, hasCursor := state.PollCursors[cursorKey]
	if !force && hasCursor && !cur.NextPollAt.IsZero() && now.Before(cur.NextPollAt) {
		return PollResult{SkippedNotDue: true, NextCursor: cur.Cursor}, nil
	}
	// Never fetch tokens or read upstream mailboxes for endpoints without an
	// active bound trigger subscription.
	if !hasActivePollSubscription(state, target.Endpoint) {
		return PollResult{SkippedUnbound: true, NextCursor: cur.Cursor}, nil
	}

	baseInterval := p.interval(target)
	batch, pollErr := adapter.Poll(ctx, target, cur.Cursor)
	if pollErr != nil {
		p.recordPollFailure(ctx, target, cursorKey, cur, now, baseInterval, pollErr)
		return PollResult{NextCursor: cur.Cursor}, pollErr
	}

	result := PollResult{
		Seeded:   batch.Seeded,
		Reseeded: batch.Reseeded,
	}
	// Dispatch all events into Service.Accept before advancing the cursor so a
	// transient Accept failure retries cleanly while already-accepted events are
	// idempotently deduplicated by Service.Accept replay keys. Always record
	// bounded backoff on Accept failures (including trigger_not_found) so a
	// rejected event never causes a tight per-tick re-read loop.
	for _, ev := range batch.Events {
		ids, dup, err := p.Service.Accept(ctx, target.Endpoint, ev)
		if err != nil {
			p.recordPollFailure(ctx, target, cursorKey, cur, now, baseInterval, err)
			return result, err
		}
		if dup {
			result.Duplicates++
		} else if len(ids) > 0 {
			result.Accepted++
		}
	}

	nextCursor := batch.NextCursor
	if nextCursor == "" {
		nextCursor = cur.Cursor
	}
	result.NextCursor = nextCursor

	updated := PollCursor{
		Cursor:              nextCursor,
		UpdatedAt:           now,
		ConsecutiveFailures: 0,
		NextPollAt:          now.Add(baseInterval),
		LastError:           "",
	}
	if err := p.Service.SetPollCursor(ctx, target.Endpoint.Org, cursorKey, updated); err != nil {
		return result, err
	}
	return result, nil
}

// Run continuously polls active targets from Targets with bounded concurrency
// and per-target in-flight isolation until ctx is canceled.
func (p *Poller) Run(ctx context.Context) {
	if p == nil || p.Service == nil || p.Targets == nil {
		return
	}
	maxConc := p.MaxConcurrency
	if maxConc <= 0 {
		maxConc = defaultPollConcurrency
	}
	tick := p.TickInterval
	if tick <= 0 {
		tick = defaultPollTick
	}
	sem := make(chan struct{}, maxConc)
	var mu sync.Mutex
	inFlight := make(map[string]struct{})
	var wg sync.WaitGroup
	defer wg.Wait()

	dispatch := func(t PollTarget) {
		key := t.Endpoint.Org + ":" + t.cursorKey()
		mu.Lock()
		if _, busy := inFlight[key]; busy {
			mu.Unlock()
			return
		}
		select {
		case sem <- struct{}{}:
			inFlight[key] = struct{}{}
			mu.Unlock()
		default:
			mu.Unlock()
			return
		}
		wg.Add(1)
		go func(target PollTarget, k string) {
			defer func() {
				mu.Lock()
				delete(inFlight, k)
				mu.Unlock()
				<-sem
				wg.Done()
			}()
			_, _ = p.PollOnce(ctx, target)
		}(t, key)
	}

	refreshInterval := p.targetRefreshInterval()
	var cachedTargets []PollTarget
	var nextRefresh time.Time
	refreshFailures := 0

	ticker := time.NewTicker(tick)
	defer ticker.Stop()
	for {
		if ctx.Err() != nil {
			return
		}
		now := p.now()
		if nextRefresh.IsZero() || !now.Before(nextRefresh) {
			fetched, err := p.Targets.PollTargets(ctx)
			if err == nil {
				cachedTargets = fetched
				refreshFailures = 0
				nextRefresh = now.Add(refreshInterval)
			} else {
				refreshFailures++
				wait := PollBackoff(refreshFailures, refreshInterval, p.maxBackoff())
				var pe *PollError
				if errors.As(err, &pe) {
					if pe.RetryAfter > wait {
						wait = pe.RetryAfter
						if wait > p.maxBackoff() {
							wait = p.maxBackoff()
						}
					}
					if pe.StatusCode == 401 || pe.StatusCode == 403 {
						cachedTargets = nil
					}
				}
				nextRefresh = now.Add(wait)
			}
		}
		for _, t := range cachedTargets {
			if ctx.Err() != nil {
				return
			}
			dispatch(t)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
