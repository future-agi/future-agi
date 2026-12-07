package trajectory

import (
	"container/list"
	"fmt"
	"testing"

	"github.com/redis/go-redis/v9"
)

// seenEvictStore is a shared-mode store (rdb != nil, so denied commits stay
// unconfirmed) whose LRU is driven directly through mergeLocked. The client
// is never dialled: mergeLocked does no Redis I/O.
func seenEvictStore(t *testing.T, capN int) *SeenStore {
	t.Helper()
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"})
	t.Cleanup(func() { _ = rdb.Close() })
	return NewSeenStoreWithOptions(rdb, SeenOptions{LRUSize: capN})
}

func seenEvictKey(i int) ItemKey {
	return ItemKey{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: fmt.Sprintf("%032x", i)}
}

// seenEvictCheckLists checks, under s.mu, that s.unconf holds exactly the
// unconfirmed entries of s.ll, in the same order.
func seenEvictCheckLists(t *testing.T, s *SeenStore, label string) {
	t.Helper()
	u := s.unconf.Front()
	n := 0
	for elem := s.ll.Front(); elem != nil; elem = elem.Next() {
		ent := elem.Value.(*lruEntry)
		if ent.confirmed {
			if ent.unconf != nil {
				t.Fatalf("%s: confirmed entry %s is linked in unconf", label, ent.key.ItemHash)
			}
			continue
		}
		n++
		if u == nil || u.Value.(*list.Element) != elem || ent.unconf != u {
			t.Fatalf("%s: unconf order differs from ll at unconfirmed entry %s", label, ent.key.ItemHash)
		}
		u = u.Next()
	}
	if u != nil || s.unconf.Len() != n {
		t.Fatalf("%s: unconf has %d entries, ll has %d unconfirmed", label, s.unconf.Len(), n)
	}
}

// With every entry confirmed (the normal case) and a cap of 200k, each new key
// evicts the LRU entry after examining one list node, not the whole list.
func TestSeenLRUEvictionVisitsBoundedAtLargeCap(t *testing.T) {
	const capN = 200_000
	const extra = 5_000
	s := seenEvictStore(t, capN)
	s.mu.Lock()
	defer s.mu.Unlock()
	for i := 0; i < capN; i++ {
		s.mergeLocked(seenEvictKey(i), 1, "v", "e", true)
	}
	if s.ll.Len() != capN || s.unconf.Len() != 0 || s.evictVisits != 0 {
		t.Fatalf("fill: len=%d unconf=%d visits=%d", s.ll.Len(), s.unconf.Len(), s.evictVisits)
	}
	for i := capN; i < capN+extra; i++ {
		before := s.evictVisits
		s.mergeLocked(seenEvictKey(i), 1, "v", "e", true)
		if d := s.evictVisits - before; d != 1 {
			t.Fatalf("insertion %d examined %d list nodes, want 1", i, d)
		}
	}
	if s.ll.Len() != capN || len(s.entries) != capN {
		t.Fatalf("cap not held: len=%d entries=%d", s.ll.Len(), len(s.entries))
	}
	// Plain LRU order among confirmed entries: the oldest keys left first.
	if _, ok := s.entries[seenEvictKey(extra-1)]; ok {
		t.Fatal("oldest confirmed key survived eviction")
	}
	if _, ok := s.entries[seenEvictKey(extra)]; !ok {
		t.Fatal("confirmed key evicted out of LRU order")
	}

	// One unconfirmed (denied) entry at the most recent end: it is evicted
	// before every older confirmed entry, still after one node.
	denied := seenEvictKey(10 * capN)
	s.mergeLocked(denied, 1, "v", "e", false)
	seenEvictCheckLists(t, s, "after denied insert")
	oldest := s.ll.Back().Value.(*lruEntry).key
	before := s.evictVisits
	s.mergeLocked(seenEvictKey(capN+extra), 1, "v", "e", true)
	if d := s.evictVisits - before; d != 1 {
		t.Fatalf("eviction of the denied entry examined %d nodes, want 1", d)
	}
	if _, ok := s.entries[denied]; ok {
		t.Fatal("unconfirmed entry survived while older confirmed entries were kept")
	}
	if _, ok := s.entries[oldest]; !ok {
		t.Fatal("confirmed LRU entry evicted while an unconfirmed entry remained")
	}
	seenEvictCheckLists(t, s, "after denied eviction")
}

// The unconfirmed list follows every transition: a denied insert links an
// entry, a touch reorders it, a same-generation authoritative merge unlinks
// it, a denied newer-generation merge links it again, and eviction takes the
// least recently used unconfirmed entry.
func TestSeenLRUUnconfirmedOrderFollowsTransitions(t *testing.T) {
	s := seenEvictStore(t, 6)
	s.mu.Lock()
	defer s.mu.Unlock()
	c1, c2, c3 := seenEvictKey(1), seenEvictKey(2), seenEvictKey(3)
	u1, u2 := seenEvictKey(11), seenEvictKey(12)
	for _, k := range []ItemKey{c1, c2, c3} {
		s.mergeLocked(k, 5, "v", "e", true)
	}
	s.mergeLocked(u1, 5, "v", "e", false)
	s.mergeLocked(u2, 5, "v", "e", false)
	seenEvictCheckLists(t, s, "two denied")
	if s.unconf.Len() != 2 || s.unconf.Back().Value.(*list.Element) != s.entries[u1] {
		t.Fatal("older denied entry is not the unconfirmed LRU")
	}

	// A same-generation non-authoritative merge only touches u1: u2 becomes
	// the least recently used unconfirmed entry.
	s.mergeLocked(u1, 5, "w", "e", false)
	seenEvictCheckLists(t, s, "touch u1")
	if s.unconf.Back().Value.(*list.Element) != s.entries[u2] {
		t.Fatal("touching u1 did not reorder the unconfirmed list")
	}

	// A same-generation authoritative merge confirms u2 and unlinks it.
	s.mergeLocked(u2, 5, "v", "e", true)
	seenEvictCheckLists(t, s, "confirm u2")
	if s.unconf.Len() != 1 || !s.entries[u2].Value.(*lruEntry).confirmed {
		t.Fatalf("authoritative merge left u2 unconfirmed (unconf=%d)", s.unconf.Len())
	}

	// A denied commit in a newer generation makes confirmed c1 an
	// unconfirmed hint again, at the most recent end.
	s.mergeLocked(c1, 6, "v", "e", false)
	seenEvictCheckLists(t, s, "denied newer generation of c1")
	if s.unconf.Len() != 2 || s.unconf.Front().Value.(*list.Element) != s.entries[c1] {
		t.Fatal("denied newer-generation merge did not link c1 at the front")
	}

	// A store-epoch change with an authoritative value confirms c1 again.
	s.mergeLocked(c1, 6, "v", "e2", true)
	seenEvictCheckLists(t, s, "new store epoch for c1")
	if s.unconf.Len() != 1 {
		t.Fatalf("epoch refill left c1 unconfirmed (unconf=%d)", s.unconf.Len())
	}
	s.mergeLocked(c1, 7, "v", "e2", false)
	seenEvictCheckLists(t, s, "c1 denied again")

	// Key 20 fills the cap of 6. The next two inserts evict the unconfirmed
	// entries, least recently used first (u1, then c1), before any
	// confirmed one, although u1 and c1 are more recent than c2 and c3.
	if s.ll.Len() != 5 {
		t.Fatalf("fixture: len=%d, want 5", s.ll.Len())
	}
	s.mergeLocked(seenEvictKey(20), 5, "v", "e", true)
	if s.ll.Len() != 6 || s.evictVisits != 0 {
		t.Fatalf("fixture: len=%d visits=%d, want 6 and 0", s.ll.Len(), s.evictVisits)
	}
	s.mergeLocked(seenEvictKey(21), 5, "v", "e", true)
	if _, ok := s.entries[u1]; ok {
		t.Fatal("u1 (unconfirmed LRU) survived")
	}
	if _, ok := s.entries[c1]; !ok {
		t.Fatal("c1 evicted before the older unconfirmed u1")
	}
	s.mergeLocked(seenEvictKey(22), 5, "v", "e", true)
	if _, ok := s.entries[c1]; ok {
		t.Fatal("unconfirmed c1 survived while confirmed entries were kept")
	}
	for _, k := range []ItemKey{c2, c3, u2} {
		if _, ok := s.entries[k]; !ok {
			t.Fatalf("confirmed %s evicted while an unconfirmed entry remained", k.ItemHash)
		}
	}
	seenEvictCheckLists(t, s, "after evictions")
	if s.unconf.Len() != 0 || s.ll.Len() != 6 {
		t.Fatalf("end state: unconf=%d len=%d", s.unconf.Len(), s.ll.Len())
	}
}
