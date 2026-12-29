package batch

import (
	"container/list"
	"context"
	"sync"
)

// sharedPlaces limits the items that all batches run at once. A free place goes to the
// tenant with the fewest running items, there to the batch with the fewest, and there to
// the item that waits longest. The last eighth is only for tenants with few running
// items. A nil one has no limit.
type sharedPlaces struct {
	mu       sync.Mutex
	most     int
	ofTenant int // the most that one tenant runs; 0 is no limit
	running  int
	tenants  map[string]*tenantPlaces
	asked    int64
}

type tenantPlaces struct {
	running int
	batches map[*places]*batchPlaces
}

type batchPlaces struct {
	running int
	waiting list.List // of placeWaiter; a cancelled one leaves without a search
}

type placeWaiter struct {
	ready chan struct{}
	asked int64
}

func (b *batchPlaces) first() placeWaiter { return b.waiting.Front().Value.(placeWaiter) }

// WithItemLimit lets the items of all batches together run at most as most calls at
// once, and those of one organization as ofOrg, where 0 is no limit.
func WithItemLimit(most, ofOrg int) Option {
	return func(p *Processor) {
		if most > 0 {
			p.items = &sharedPlaces{most: most, ofTenant: ofOrg, tenants: make(map[string]*tenantPlaces)}
		}
	}
}

// take waits for a place for an item of p. It reports false, and holds none, once ctx or
// stop ends.
func (g *sharedPlaces) take(ctx context.Context, stop <-chan struct{}, p *places) bool {
	if g == nil {
		return true
	}
	ready := make(chan struct{})
	g.mu.Lock()
	t := g.tenants[p.tenant]
	if t == nil {
		t = &tenantPlaces{batches: make(map[*places]*batchPlaces)}
		g.tenants[p.tenant] = t
	}
	b := t.batches[p]
	if b == nil {
		b = &batchPlaces{}
		t.batches[p] = b
	}
	g.asked++
	item := b.waiting.PushBack(placeWaiter{ready, g.asked})
	g.next()
	g.mu.Unlock()
	select {
	case <-ready:
		return true
	case <-ctx.Done():
	case <-stop:
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	select {
	case <-ready: // it got its place just now
		return true
	default:
	}
	b.waiting.Remove(item)
	g.dropIdle(p)
	return false
}

// leave gives back the place of an item of p.
func (g *sharedPlaces) leave(p *places) {
	if g == nil {
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	t := g.tenants[p.tenant]
	t.batches[p].running--
	t.running--
	g.running--
	g.dropIdle(p)
	g.next()
}

func (g *sharedPlaces) dropIdle(p *places) {
	t := g.tenants[p.tenant]
	if b := t.batches[p]; b.running == 0 && b.waiting.Len() == 0 {
		delete(t.batches, p)
	}
	if len(t.batches) == 0 {
		delete(g.tenants, p.tenant)
	}
}

// mayRun reports whether an item of t may take a free place. g.mu is held.
func (g *sharedPlaces) mayRun(t *tenantPlaces) bool {
	if g.ofTenant > 0 && t.running >= g.ofTenant {
		return false
	}
	return g.running < g.most-g.most/8 || t.running < max(g.most/32, 1)
}

// next gives the free places to the items that wait. g.mu is held.
func (g *sharedPlaces) next() {
	for g.running < g.most {
		var of *tenantPlaces
		var to *batchPlaces
		var oldest int64
		for _, t := range g.tenants {
			if !g.mayRun(t) || of != nil && t.running > of.running {
				continue
			}
			b, asked := t.next()
			if b != nil && (of == nil || t.running < of.running || asked < oldest) {
				of, to, oldest = t, b, asked
			}
		}
		if to == nil {
			return
		}
		close(to.waiting.Remove(to.waiting.Front()).(placeWaiter).ready)
		to.running++
		of.running++
		g.running++
	}
}

// next is the batch whose item gets the tenant's next place, nil when none waits, and
// when the tenant's oldest item asked.
func (t *tenantPlaces) next() (to *batchPlaces, oldest int64) {
	for _, b := range t.batches {
		if b.waiting.Len() == 0 {
			continue
		}
		asked := b.first().asked
		if to == nil || b.running < to.running || b.running == to.running && asked < to.first().asked {
			to = b
		}
		if oldest == 0 || asked < oldest {
			oldest = asked
		}
	}
	return to, oldest
}
