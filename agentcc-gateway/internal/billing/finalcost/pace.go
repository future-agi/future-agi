package finalcost

import (
	"math"
	"sync"
	"time"
)

const (
	firstGap    = 50 * time.Millisecond
	greatestGap = 5 * time.Second
	backOff     = 5 * time.Second // without a Retry-After
	longestStop = 5 * time.Minute // whatever the Retry-After: a call must still end in time
	longestTurn = 2 * time.Second // a worker waits for its turn that long with a call in hand

	// gapLife is how fast a gap shrinks. A gap that shrinks below the provider's limit
	// costs a pause, so it takes minutes, however many lookups there are.
	gapLife = 10 * time.Minute
)

// pacer keeps the lookups below what a provider allows. No lookup waits until the
// provider refuses one. Then all lookups at that provider pause, with any key and in
// every replica (Store.Pause): a provider can count them together. After the pause each
// replica has a gap between its lookups, which grows with every pause and shrinks slowly
// between them.
type pacer struct {
	mu        sync.Mutex
	providers map[string]*pace // by provider
}

type pace struct {
	next        time.Time // no lookup before
	gap         time.Duration
	shrunk      time.Time // the gap is right for this time, and shrinks from then on
	slowed      time.Time // when the last pause began here
	pausedUntil time.Time
}

// turn returns how long to wait before a lookup at provider. ok is false when that is
// too long to wait for; the turn is then not taken.
func (p *pacer) turn(provider string, now time.Time) (wait time.Duration, ok bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	k := p.providers[provider]
	if k == nil {
		return 0, true
	}
	wait = max(k.next.Sub(now), 0)
	if wait > longestTurn {
		return wait, false
	}
	if age := now.Sub(k.shrunk); age > 0 {
		k.gap = time.Duration(float64(k.gap) * math.Exp(-float64(age)/float64(gapLife)))
		k.shrunk = now
	}
	k.next = now.Add(wait + k.gap)
	if wait == 0 && k.gap < firstGap/10 {
		delete(p.providers, provider)
	}
	return wait, true
}

// slowedSince reports whether a pause for provider began after turn. A turn from before does
// not count any more.
func (p *pacer) slowedSince(provider string, turn time.Time) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	k := p.providers[provider]
	return k != nil && k.slowed.After(turn)
}

// refused notes that the provider refused a lookup at provider, and asked for a pause of
// retryAfter, 0 for none. It returns the pause's end.
func (p *pacer) refused(provider string, now time.Time, retryAfter time.Duration) (until time.Time) {
	if retryAfter == 0 {
		retryAfter = backOff
	}
	until = now.Add(min(retryAfter, longestStop))
	p.paused(provider, now, until)
	return until
}

// paused notes a pause for provider, which this or another replica began. The gap grows once
// for each pause: lookups that were under way are refused too, and say nothing new.
func (p *pacer) paused(provider string, now, until time.Time) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if !until.After(now) {
		return
	}
	k := p.providers[provider]
	if k == nil {
		if p.providers == nil {
			p.providers = map[string]*pace{}
		}
		k = &pace{}
		p.providers[provider] = k
	}
	if now.After(k.pausedUntil) {
		k.slowed = now
		k.gap = min(max(k.gap*3/2, firstGap), greatestGap)
	}
	if until.After(k.pausedUntil) {
		k.pausedUntil, k.shrunk = until, until
	}
	if until.After(k.next) {
		k.next = until
	}
}
