package room

import (
	"cmp"
	"context"
	"slices"
	"sync"
)

// Texts bounds the memory of texts while they arrive. A text whose size is not known
// takes its memory in steps and keeps what it has while it waits for more, so many could
// wait for each other for ever. Texts prevents that: it keeps enough free for some of
// them to arrive whole. When there is no room for an ordinary step, it picks such a text
// and sets aside all that this one can still need.
type Texts struct {
	usual int64 // the most that an ordinary text needs

	mu     sync.Mutex
	limit  int64 // what all texts hold together, with the loan
	loan   loan
	used   int64
	held   map[string]int64 // by caller
	picked []*Text
	line   []*textStep // that wait, the oldest text first
	texts  int64       // that have come so far
}

// Text is what one text holds of Texts. It is not for concurrent use.
type Text struct {
	texts  *Texts
	caller string
	most   int64 // that it can need
	held   int64
	number int64 // of its place in the line, by when it came
	passed int64 // the room that later texts have got to begin, while this one waited
}

type textStep struct {
	text   *Text
	n      int64
	served chan struct{}
}

// NewTexts returns a room of limit bytes for texts, most of which need at most usual. It
// has room for four of those. One that needs more than the room has arrives alone.
func NewTexts(limit, usual int64) *Texts {
	return &Texts{limit: max(limit, 4*usual), usual: usual, held: make(map[string]int64)}
}

// Borrow lets the texts that find no room use memory of lender. Call it before the first
// text.
func (r *Texts) Borrow(lender Lender) {
	r.loan = loan{from: lender, part: r.usual}
	lender.Notify(func() {
		r.mu.Lock()
		defer r.mu.Unlock()
		r.serve()
	})
}

// Text is a text of caller that needs at most most bytes. Close gives back what it holds.
func (r *Texts) Text(caller string, most int64) *Text {
	return &Text{texts: r, caller: caller, most: most}
}

// Held is what the text holds.
func (t *Text) Held() int64 { return t.held }

// Take adds n bytes, up to the most that the text can need. It waits for them until ctx
// ends, and reports whether it waited.
func (t *Text) Take(ctx context.Context, n int64) (waited bool, err error) {
	r := t.texts
	r.mu.Lock()
	n = min(n, t.most-t.held)
	if n <= 0 {
		r.mu.Unlock()
		return false, nil
	}
	w := &textStep{text: t, n: n, served: make(chan struct{})}
	if t.number == 0 {
		r.texts++
		t.number = r.texts
	}
	i, _ := slices.BinarySearchFunc(r.line, t.number, func(w *textStep, n int64) int { return cmp.Compare(w.text.number, n) })
	r.line = slices.Insert(r.line, i, w)
	r.serve()
	waited = slices.Contains(r.line, w)
	r.mu.Unlock()
	if !waited {
		return false, nil
	}

	select {
	case <-w.served:
		return true, nil
	case <-ctx.Done():
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if i := slices.Index(r.line, w); i >= 0 {
		r.line = slices.Delete(r.line, i, i+1)
		r.serve() // those behind it may start now
	}
	return true, ctx.Err()
}

// Arrived says that the text is whole and holds n bytes.
func (t *Text) Arrived(n int64) {
	r := t.texts
	r.mu.Lock()
	defer r.mu.Unlock()
	r.drop(t)
	t.most = min(n, t.held)
	r.add(t, t.most-t.held)
	r.serve()
}

// Close gives back all that the text holds.
func (t *Text) Close() { t.Arrived(0) }

func (r *Texts) add(t *Text, n int64) {
	t.held += n
	r.used += n
	if r.held[t.caller] += n; r.held[t.caller] == 0 {
		delete(r.held, t.caller)
	}
}

func (r *Texts) drop(t *Text) {
	if i := slices.Index(r.picked, t); i >= 0 {
		r.picked = slices.Delete(r.picked, i, i+1)
	}
}

// serve gives the steps in line their bytes, as long as they fit, and borrows for those
// that do not.
func (r *Texts) serve() {
	r.limit -= r.loan.giveBack(r.free(), len(r.line) > 0)
	r.serveFitting()
	for len(r.line) > 0 {
		more := r.loan.take()
		if more == 0 {
			return
		}
		r.limit += more
		r.serveFitting()
	}
}

func (r *Texts) serveFitting() {
	for {
		next := -1
		begun, due := r.begunCallers(), []*textStep(nil)
		for i, w := range r.line {
			if (next < 0 || r.before(w.text, r.line[next].text)) && r.fits(w, begun, due) {
				next = i
			}
			if w.text.passed >= r.limit {
				due = append(due, w)
			}
		}
		if next < 0 {
			return
		}
		w := r.line[next]
		r.line = slices.Delete(r.line, next, next+1)
		room := w.n
		if !r.ordinary(w) && !slices.Contains(r.picked, w.text) {
			r.picked = append(r.picked, w.text)
			room = w.text.most
		}
		if w.text.held == 0 {
			for _, older := range r.line[:next] {
				older.text.passed += room
			}
		}
		r.add(w.text, w.n)
		close(w.served)
	}
}

// mayBegin reports whether a text that holds nothing may begin. It does not go before
// the texts of its caller that have begun, nor before one that is due: one that others
// have passed with more than the room holds. A caller may still pass an ordinary one
// that is due, when it holds no more than the caller of that one. begun is the callers
// with a text that has begun and waits, and due is the older texts that are due.
func (r *Texts) mayBegin(w *textStep, begun map[string]bool, due []*textStep) bool {
	for _, o := range due {
		if o.text.most > r.usual || r.held[w.text.caller] > r.held[o.text.caller] || o.text.caller == w.text.caller {
			return false
		}
	}
	return !begun[w.text.caller]
}

// before reports whether a goes before b, which is older: a text that has begun goes
// before one that has not, and then the one whose caller holds less.
func (r *Texts) before(a, b *Text) bool {
	if (a.held > 0) != (b.held > 0) {
		return a.held > 0
	}
	return r.held[a.caller] < r.held[b.caller]
}

func (r *Texts) fits(w *textStep, begun map[string]bool, due []*textStep) bool {
	if slices.Contains(r.picked, w.text) {
		return true
	}
	if w.text.held == 0 && !r.mayBegin(w, begun, due) {
		return false
	}
	return r.ordinary(w) || r.canPick(w.text)
}

// ordinary reports whether the step leaves enough for two texts to be picked, and as much
// for others as its caller then holds in such steps. Two, because one that was picked can
// keep its memory for long after it has arrived. When two are picked, it still leaves
// enough for one.
func (r *Texts) ordinary(w *textStep) bool {
	own, keep := r.held[w.text.caller]+w.n, 2*r.usual
	for _, p := range r.picked {
		if p == w.text {
			return false
		}
		if keep -= p.most; p.caller == w.text.caller {
			own -= p.held
		}
	}
	return own <= r.free()-w.n-max(keep, r.usual)
}

// canPick reports whether all that t can still need is free. A caller that holds other
// texts leaves enough for one of two other callers each: texts can stay for long after
// they have arrived. When all texts that hold something wait,
// one goes on in any case, also one that needs more than the room.
func (r *Texts) canPick(t *Text) bool {
	left := r.free() - (t.most - t.held)
	if r.held[t.caller] > t.held {
		left -= 2 * r.usual
	}
	return left >= 0 || r.allWait()
}

func (r *Texts) allWait() bool {
	if len(r.picked) > 0 {
		return false
	}
	var held int64
	for _, w := range r.line {
		held += w.text.held
	}
	return held == r.used
}

// begunCallers is the callers with a text in line that has begun.
func (r *Texts) begunCallers() map[string]bool {
	callers := make(map[string]bool)
	for _, w := range r.line {
		if w.text.held > 0 {
			callers[w.text.caller] = true
		}
	}
	return callers
}

// free is what no text holds and none that was picked can still need.
func (r *Texts) free() int64 {
	free := r.limit - r.used
	for _, p := range r.picked {
		free -= p.most - p.held
	}
	return free
}
