package room

// Lender has memory that is often free. Its methods must not call a room.
type Lender interface {
	// Lend gives n bytes of it away, or reports false.
	Lend(n int64) bool
	GiveBack(n int64)
	// Wanted reports whether the owner of the memory needs some of it back.
	Wanted() bool
	// Notify names a function to call when Wanted gets true, and when Lend may give what
	// it has refused. The lender calls it outside all calls of its other methods.
	Notify(changed func())
}

// loan is what a room has of a Lender, in parts of one size.
type loan struct {
	from       Lender
	part, lent int64
}

// take borrows one part more, and returns its size, 0 when there is none.
func (l *loan) take() int64 {
	if l.from == nil || !l.from.Lend(l.part) {
		return 0
	}
	l.lent += l.part
	return l.part
}

// giveBack returns what the room does not need of its free bytes, and how much that is. A
// call that waits in the room keeps the loan, unless the owner wants it.
func (l *loan) giveBack(free int64, waits bool) (given int64) {
	for l.lent > 0 {
		keep := 3 * l.part // so that the next calls fit too
		if l.from.Wanted() {
			keep = l.part
		} else if waits {
			break
		}
		if free-given < keep {
			break
		}
		l.lent -= l.part
		given += l.part
		l.from.GiveBack(l.part)
	}
	return given
}
