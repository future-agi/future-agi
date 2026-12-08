package trajectory

import (
	"context"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// Regression tests for the seen-store review findings. Each test drives the
// exact state the corresponding fix changes; see the evidence README for the
// red tree and red/green receipts of every row.

// seenR4HMGetHook records the keys of every HMGET and can park one pipeline
// that reads a key of a chosen project AFTER Redis answered it, so the caller
// observes the pre-erase reply only once the test releases it.
type seenR4HMGetHook struct {
	mu      sync.Mutex
	keys    []string
	park    string        // project id whose next HMGET pipeline is parked
	reached chan struct{} // closed once the parked pipeline has its reply
	release chan struct{} // closed by the test to let it return
}

func (h *seenR4HMGetHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h *seenR4HMGetHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		h.record([]redis.Cmder{cmd})
		return next(ctx, cmd)
	}
}

func (h *seenR4HMGetHook) record(cmds []redis.Cmder) (parks bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, c := range cmds {
		if strings.ToLower(c.Name()) != "hmget" || len(c.Args()) < 2 {
			continue
		}
		key, _ := c.Args()[1].(string)
		h.keys = append(h.keys, key)
		if h.park != "" && strings.HasPrefix(key, seenKeyPrefix+h.park+":") {
			parks = true
		}
	}
	if parks {
		h.park = ""
	}
	return parks
}

func (h *seenR4HMGetHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		parks := h.record(cmds)
		err := next(ctx, cmds)
		if parks {
			close(h.reached)
			<-h.release
		}
		return err
	}
}

func (h *seenR4HMGetHook) hmgetKeys() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]string(nil), h.keys...)
}

// hookedStore is env.store over its own client carrying hook, so only this
// store's commands are recorded or parked.
func (e *seenV2Env) hookedStore(opts SeenOptions, hook redis.Hook) *SeenStore {
	rdb := redis.NewClient(&redis.Options{Addr: e.mr.Addr()})
	rdb.AddHook(hook)
	e.t.Cleanup(func() { _ = rdb.Close() })
	if opts.LRUSize == 0 {
		opts.LRUSize = 10_000
	}
	if opts.MaxReuseAge == 0 {
		opts.MaxReuseAge = seenV2Age
	}
	if opts.MemoryProbe == nil {
		opts.MemoryProbe = seenTestMemoryProbe
	}
	s := NewSeenStoreWithOptions(rdb, opts)
	s.nowFn = e.clock.now
	return s
}

func seenR4LiveEntries(s *SeenStore, projectID string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for k, elem := range s.entries {
		ent := elem.Value.(*lruEntry)
		if k.ProjectID == projectID && ent.projEpoch == s.projEpoch[projectID] {
			n++
		}
	}
	return n
}

func seenR4LRUValue(s *SeenStore, k ItemKey) (string, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	elem, ok := s.entries[k]
	if !ok {
		return "", false
	}
	ent := elem.Value.(*lruEntry)
	if ent.projEpoch != s.projEpoch[k.ProjectID] {
		return "", false
	}
	return ent.value, true
}

func seenR4ProjectKeys(env *seenV2Env, projectID string) []string {
	var out []string
	for _, k := range env.mr.Keys() {
		if strings.HasPrefix(k, seenKeyPrefix+projectID+":") {
			out = append(out, k)
		}
	}
	return out
}

// F3: a warm collector (LRU populated by its own commit) and a cold collector
// (fresh store) over the same Redis make identical decisions when the commit
// is g, g-1, g-2, g-3 or g-4 generations old, for both committers, through a
// refresh/re-poll, and agree on the first committer afterwards.
func TestSeenF3DifferentReuseWindowsKeepWarmColdParity(t *testing.T) {
	type decision struct {
		Class SeenClass
		Write bool
	}
	want := map[int]SeenClass{0: SeenReuseOther, 1: SeenReuseOther, 2: SeenRefresh, 3: SeenRefresh, 4: SeenNew}
	for back := 0; back <= 4; back++ {
		t.Run("g-"+string(rune('0'+back)), func(t *testing.T) {
			env := newSeenV2Env(t)
			ctx := context.Background()
			item := seenV2Items(seenV2Pid)[:1]
			k := item[0].Key()
			warm := env.pod()
			warm.Commit(ctx, item, SeenStamp{At: seenV2T0, Committer: seenV2TokA})
			if _, ok := seenR4LRUValue(warm, k); !ok {
				t.Fatal("warm store has no LRU entry after its commit")
			}
			env.advance(time.Duration(back) * seenV2Rlen)
			cold := env.pod()

			check := func(s *SeenStore, caller string) (SeenCheck, decision) {
				c := s.Check(ctx, item, caller)
				return c, decision{c.Decisions[0].Class, c.Decisions[0].Write}
			}
			wA, warmA := check(warm, seenV2TokA)
			cA, coldA := check(cold, seenV2TokA)
			_, warmB := check(warm, seenV2TokB)
			cB, coldB := check(cold, seenV2TokB)
			if warmA != coldA || warmB != coldB {
				t.Fatalf("warm/cold diverge: A warm=%+v cold=%+v; B warm=%+v cold=%+v", warmA, coldA, warmB, coldB)
			}
			if warmB.Class != want[back] {
				t.Fatalf("committer B class=%s, want %s", warmB.Class, want[back])
			}
			// Refresh/re-poll: B's write lands first (cold collector), A's
			// second (warm collector); both must then credit B.
			now := env.clock.now()
			cold.CommitChecked(ctx, cB, SeenStamp{At: now, Committer: seenV2TokB})
			warm.CommitChecked(ctx, wA, SeenStamp{At: now, Committer: seenV2TokA})
			_ = cA
			first := ""
			if wA.Decisions[0].Write || cB.Decisions[0].Write {
				first = env.mr.HGet(SeenKey(seenV2Pid, env.epoch(), item[0].ScopeID, seenGen(now, seenV2Rlen)), item[0].ItemHash)
				if c, _ := parseSeenValue(first); c != seenV2TokB {
					t.Fatalf("first committer in Redis=%q, want %s", first, seenV2TokB)
				}
			}
			fresh := env.pod()
			for _, caller := range []string{seenV2TokA, seenV2TokB} {
				_, w := check(warm, caller)
				_, c := check(cold, caller)
				_, f := check(fresh, caller)
				if w != c || c != f {
					t.Fatalf("re-poll as %s diverges: warm=%+v cold=%+v fresh=%+v", caller, w, c, f)
				}
			}
			if first != "" {
				for name, s := range map[string]*SeenStore{"warm": warm, "cold": cold, "fresh": fresh} {
					if v, ok := seenR4LRUValue(s, k); !ok || v != first {
						t.Fatalf("%s LRU first committer=%q (present=%v), Redis=%q", name, v, ok, first)
					}
				}
			}
		})
	}
}

// F5: two collectors with different generation lengths share Redis while
// their NUMERIC generations coincide. Pod A (24h reuse, R=12h) commits at
// seenV2T0 in generation g. Pod B (48h reuse, R=24h) runs at the instant whose
// 24h generation is also g. A's key is still alive in Redis. B must start
// cold and must not read any key A wrote.
func TestSeenF5GenerationLengthIsPartOfRedisIdentity(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	items := seenV2Items(seenV2Pid)
	a := env.pod()
	a.Commit(ctx, items, SeenStamp{At: seenV2T0, Committer: seenV2TokA})
	aKeys := env.seenKeys()
	if len(aKeys) == 0 {
		t.Fatal("pod A wrote no seen keys")
	}
	g := seenGen(seenV2T0, seenV2Rlen)
	bNow := time.Unix(g*86400, 0)
	if seenGen(bNow, 24*time.Hour) != g {
		t.Fatalf("fixture: pod B generation %d != %d", seenGen(bNow, 24*time.Hour), g)
	}
	hook := &seenR4HMGetHook{}
	b := env.hookedStore(SeenOptions{MaxReuseAge: 48 * time.Hour}, hook)
	b.nowFn = func() time.Time { return bNow }
	check := b.Check(ctx, items, seenV2TokB)
	for i, d := range check.Decisions {
		if d.Class != SeenNew {
			t.Fatalf("item %d (%s): pod B class=%s, want %s (numeric generation aliased)", i, d.Item.ScopeID, d.Class, SeenNew)
		}
	}
	read := hook.hmgetKeys()
	if len(read) == 0 {
		t.Fatal("pod B performed no Redis lookup")
	}
	for _, rk := range read {
		for _, ak := range aKeys {
			if rk == ak {
				t.Fatalf("pod B read key %s written by pod A", rk)
			}
		}
	}
}

// F6: one commit of several items sharing a key. With a stamp whose expiry is
// already past, no seen key may survive without a TTL; a normal multi-field
// commit gets exactly the generation expiry.
func TestSeenF6MultiFieldCommitAlwaysExpires(t *testing.T) {
	shared := func(pid string) []Item {
		var out []Item
		for _, h := range []string{seenV2HashA, seenV2HashB, "cccccccccccccccccccccccccccccccc"} {
			out = append(out, Item{ProjectID: pid, ScopeID: seenV2Sess, ItemHash: h, ItemType: "message", Content: `{"role":"user","content":"` + h + `"}`})
		}
		return out
	}
	t.Run("expiry_already_past", func(t *testing.T) {
		env := newSeenV2Env(t)
		past := seenV2T0.Add(-5 * 24 * time.Hour)
		if !seenExpireAt(seenGen(past, seenV2Rlen), seenV2Rlen).Before(seenV2T0) {
			t.Fatal("fixture: stamp expiry is not in the past")
		}
		env.pod().Commit(context.Background(), shared(seenV2Pid), SeenStamp{At: past, Committer: seenV2TokA})
		for _, key := range env.seenKeys() {
			if ttl := env.mr.TTL(key); ttl <= 0 {
				t.Fatalf("key %s survived with TTL %s", key, ttl)
			}
		}
		// Every field's deadline has passed, so nothing may be left at all.
		if keys := env.seenKeys(); len(keys) != 0 {
			t.Fatalf("already-expired commit left keys %v", keys)
		}
	})
	t.Run("normal_multi_field", func(t *testing.T) {
		env := newSeenV2Env(t)
		env.pod().Commit(context.Background(), shared(seenV2Pid), SeenStamp{At: seenV2T0, Committer: seenV2TokA})
		keys := env.seenKeys()
		if len(keys) != 1 {
			t.Fatalf("want one shared key, got %v", keys)
		}
		want := seenExpireAt(seenGen(seenV2T0, seenV2Rlen), seenV2Rlen).Sub(seenV2T0)
		if ttl := env.mr.TTL(keys[0]); ttl != want {
			t.Fatalf("key %s TTL=%s, want %s", keys[0], ttl, want)
		}
		if n, _ := env.mr.HKeys(keys[0]); len(n) != 3 {
			t.Fatalf("key %s fields=%v, want 3", keys[0], n)
		}
	})
}

// F7: a Check whose HMGET was answered before the project's state was erased
// returns only after the erasure completed. It must not repopulate the LRU,
// Redis must hold nothing for the project, a fresh Check is New and the
// neighbouring project is untouched. Deterministic: channels, no sleeps.
func TestSeenF7EraseWinsOverStaleRead(t *testing.T) {
	erasures := map[string]func(*SeenStore, []Item){
		"erase_project": func(s *SeenStore, items []Item) {
			if _, err := s.EraseProject(context.Background(), seenV2Pid); err != nil {
				panic(err)
			}
		},
		"forget": func(s *SeenStore, items []Item) { s.Forget(context.Background(), items) },
	}
	for name, erase := range erasures {
		t.Run(name, func(t *testing.T) {
			env := newSeenV2Env(t)
			ctx := context.Background()
			items := seenV2Items(seenV2Pid)
			neighbor := seenV2Items(seenV2Pid2)
			env.pod().Commit(ctx, items, SeenStamp{At: seenV2T0, Committer: seenV2TokA})
			env.pod().Commit(ctx, neighbor, SeenStamp{At: seenV2T0, Committer: seenV2TokA})
			neighborKeys := seenR4ProjectKeys(env, seenV2Pid2)

			hook := &seenR4HMGetHook{park: seenV2Pid, reached: make(chan struct{}), release: make(chan struct{})}
			s := env.hookedStore(SeenOptions{}, hook)
			done := make(chan SeenCheck)
			go func() { done <- s.Check(ctx, items, seenV2TokB) }()
			<-hook.reached // Redis answered with the pre-erase values
			erase(s, items)
			close(hook.release)
			<-done

			if n := seenR4LiveEntries(s, seenV2Pid); n != 0 {
				t.Fatalf("stale read repopulated %d LRU entries after erasure", n)
			}
			if keys := seenR4ProjectKeys(env, seenV2Pid); len(keys) != 0 {
				t.Fatalf("erased project kept Redis keys %v", keys)
			}
			seenV2WantAll(t, "fresh check after erasure", s.Check(ctx, items, seenV2TokB), SeenNew)
			if got := seenR4ProjectKeys(env, seenV2Pid2); strings.Join(got, ",") != strings.Join(neighborKeys, ",") {
				t.Fatalf("neighbour keys changed: %v -> %v", neighborKeys, got)
			}
			seenV2WantAll(t, "neighbour after erasure", s.Check(ctx, neighbor, seenV2TokB), SeenReuseOther)
		})
	}
}

func deniedAdmissionStore(env *seenV2Env, cap int) *SeenStore {
	return env.store(SeenOptions{LRUSize: cap, RedisMaxBytes: 1, RedisMaxFraction: -1,
		MemoryProbe: func(context.Context) (int64, int64, error) { return 2, 0, nil }})
}

// D1: a denied store first records X locally as committer B while Redis is
// empty; then an admitted store commits X as committer A to Redis. The Redis
// winner must beat the denied local hint.
func TestSeenD1RedisWinnerBeatsDeniedLocalHint(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	local := deniedAdmissionStore(env, 4)
	local.Commit(ctx, item, SeenStamp{Committer: seenV2TokB})
	if keys := env.seenKeys(); len(keys) != 0 {
		t.Fatalf("denied store wrote shared keys %v", keys)
	}
	if v, ok := seenR4LRUValue(local, item[0].Key()); !ok || v != seenV2TokB {
		t.Fatalf("denied store LRU entry=%q present=%v, want %s", v, ok, seenV2TokB)
	}
	env.pod().Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if len(env.seenKeys()) == 0 {
		t.Fatal("admitted store wrote no shared key")
	}
	if got := local.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("denied local hint answered %s, Redis winner (committer A) means %s", got, SeenReuseOther)
	}
}

// D2 (behaviour preservation): with Redis empty, a denied admission still
// classifies locally but is never promoted to shared state.
func TestSeenD2RedisEmptyUsesUnconfirmedLocalClassification(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	s := deniedAdmissionStore(env, 4)
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("local denied classification=%s, want %s", got, SeenReuseOther)
	}
	if got := s.Check(ctx, item, seenV2TokA).Decisions[0].Class; got != SeenReuseSelf {
		t.Fatalf("local denied self classification=%s, want %s", got, SeenReuseSelf)
	}
	if keys := env.seenKeys(); len(keys) != 0 {
		t.Fatalf("denied admission promoted keys: %v", keys)
	}
	// Two generations later the denied entry is in the refresh window: with
	// Redis still empty it classes the item Refresh (a fresh copy is
	// written), through the older-generation branch of the denied fallback.
	env.advance(2 * seenV2Rlen)
	d := s.Check(ctx, item, seenV2TokB).Decisions[0]
	if d.Class != SeenRefresh || !d.Write {
		t.Fatalf("denied entry two generations old=%s write=%v, want %s write=true", d.Class, d.Write, SeenRefresh)
	}
	env.advance(2 * seenV2Rlen)
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("denied entry outlived the reuse window: %s", got)
	}
}

// D3: one store, LRU capacity 2. X is committed while admitted (confirmed),
// Y while denied (unconfirmed, newer), Z while admitted. The cap holds and the
// denied Y is evicted, not the older confirmed X.
func TestSeenD3DeniedEntriesRespectCapAndEvictFirst(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	var mu sync.Mutex
	admit := true
	s := env.store(SeenOptions{LRUSize: 2, MemoryProbe: func(context.Context) (int64, int64, error) {
		mu.Lock()
		defer mu.Unlock()
		if admit {
			return 1 << 20, 128 << 20, nil
		}
		return 1 << 20, 1, nil // 0.7 * 1 byte: no usable store budget
	}})
	commit := func(it Item, admitted bool) {
		mu.Lock()
		admit = admitted
		mu.Unlock()
		s.memValid = false // take a fresh sample for this commit (single goroutine)
		s.Commit(ctx, []Item{it}, SeenStamp{Committer: seenV2TokA})
	}
	x := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: "11111111111111111111111111111111"}
	y := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: "22222222222222222222222222222222"}
	z := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: "33333333333333333333333333333333"}
	commit(x, true)
	commit(y, false)
	if v := env.mr.HGet(SeenKey(seenV2Pid, env.epoch(), seenV2Sess, seenGen(seenV2T0, seenV2Rlen)), y.ItemHash); v != "" {
		t.Fatalf("fixture: denied commit of Y reached Redis (%q)", v)
	}
	commit(z, true)
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.ll.Len() > 2 || len(s.entries) > 2 {
		t.Fatalf("LRU cap 2 exceeded: len=%d entries=%d", s.ll.Len(), len(s.entries))
	}
	if _, ok := s.entries[x.Key()]; !ok {
		t.Fatal("confirmed X was evicted while an unconfirmed entry remained")
	}
	if _, ok := s.entries[y.Key()]; ok {
		t.Fatal("unconfirmed Y survived; it must be evicted before confirmed entries")
	}
	if _, ok := s.entries[z.Key()]; !ok {
		t.Fatal("newest Z missing")
	}
}

// D4 (behaviour preservation): reset/erase removes denied local entries, and
// the nil-Redis store keeps its local-only behaviour.
func TestSeenD4ResetAndEraseClearDeniedEntries(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	s := deniedAdmissionStore(env, 4)
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	s.Forget(ctx, item)
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("forget left denied entry: %s", got)
	}
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if _, err := s.EraseProject(ctx, seenV2Pid); err != nil {
		t.Fatal(err)
	}
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("erase left denied entry: %s", got)
	}
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	s.InvalidateProject(seenV2Pid)
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("reset left denied entry: %s", got)
	}
	local := NewSeenStoreWithOptions(nil, SeenOptions{Now: env.clock.now})
	local.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if got := local.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("nil Redis changed local behavior: %s", got)
	}
	env.advance(2 * seenV2Rlen)
	if got := local.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenRefresh {
		t.Fatalf("nil Redis refresh window changed: %s", got)
	}
}

// seenR4ParkHook parks the first command or pipeline that contains cmd until
// release is closed: AFTER Redis executed it, or BEFORE when before is set.
type seenR4ParkHook struct {
	cmd     string
	before  bool
	once    sync.Once
	reached chan struct{}
	release chan struct{}
}

func newSeenR4ParkHook(cmd string) *seenR4ParkHook {
	return &seenR4ParkHook{cmd: cmd, reached: make(chan struct{}), release: make(chan struct{})}
}

func (h *seenR4ParkHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h *seenR4ParkHook) park(cmds []redis.Cmder) {
	for _, c := range cmds {
		if strings.ToLower(c.Name()) == h.cmd {
			parked := false
			h.once.Do(func() { parked = true })
			if parked {
				close(h.reached)
				<-h.release
			}
			return
		}
	}
}

func (h *seenR4ParkHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if h.before {
			h.park([]redis.Cmder{cmd})
			return next(ctx, cmd)
		}
		err := next(ctx, cmd)
		h.park([]redis.Cmder{cmd})
		return err
	}
}

func (h *seenR4ParkHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		if h.before {
			h.park(cmds)
			return next(ctx, cmds)
		}
		err := next(ctx, cmds)
		h.park(cmds)
		return err
	}
}

// F7 (erasure window): a Check that starts while the erasure is between its
// local invalidation and its Redis removal must not refill the LRU either.
func TestSeenF7CheckDuringEraseDoesNotRefill(t *testing.T) {
	cases := map[string]struct {
		cmd   string
		erase func(*SeenStore, []Item)
	}{
		"erase_project_scan": {"scan", func(s *SeenStore, _ []Item) { _, _ = s.EraseProject(context.Background(), seenV2Pid) }},
		"forget_hdel":        {"hdel", func(s *SeenStore, items []Item) { s.Forget(context.Background(), items) }},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			env := newSeenV2Env(t)
			ctx := context.Background()
			items := seenV2Items(seenV2Pid)
			env.pod().Commit(ctx, items, SeenStamp{At: seenV2T0, Committer: seenV2TokA})
			hook := newSeenR4ParkHook(tc.cmd)
			hook.before = tc.cmd == "hdel" // HDEL not yet sent; SCAN done, UNLINK not yet sent
			s := env.hookedStore(SeenOptions{}, hook)
			done := make(chan struct{})
			go func() { tc.erase(s, items); close(done) }()
			<-hook.reached // local state invalidated, Redis not yet cleared
			s.Check(ctx, items, seenV2TokB)
			close(hook.release)
			<-done
			if keys := seenR4ProjectKeys(env, seenV2Pid); tc.cmd == "scan" && len(keys) != 0 {
				t.Fatalf("erased project kept Redis keys %v", keys)
			}
			if n := seenR4LiveEntries(s, seenV2Pid); n != 0 {
				t.Fatalf("check during erasure refilled %d LRU entries", n)
			}
			seenV2WantAll(t, "fresh check after erasure", s.Check(ctx, items, seenV2TokB), SeenNew)
		})
	}
}

// F7 (isolation): erasing one project does not discard another project's
// in-flight read answered in the same Check.
func TestSeenF7EraseFenceIsPerProject(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	items := seenV2Items(seenV2Pid)
	neighbor := seenV2Items(seenV2Pid2)
	env.pod().Commit(ctx, append(append([]Item(nil), items...), neighbor...), SeenStamp{At: seenV2T0, Committer: seenV2TokA})
	hook := &seenR4HMGetHook{park: seenV2Pid, reached: make(chan struct{}), release: make(chan struct{})}
	s := env.hookedStore(SeenOptions{}, hook)
	done := make(chan SeenCheck)
	go func() { done <- s.Check(ctx, append(append([]Item(nil), items...), neighbor...), seenV2TokB) }()
	<-hook.reached
	if _, err := s.EraseProject(ctx, seenV2Pid); err != nil {
		t.Fatal(err)
	}
	close(hook.release)
	res := <-done
	for _, d := range res.Decisions {
		want := SeenNew
		if d.Item.ProjectID == seenV2Pid2 {
			want = SeenReuseOther
		}
		if d.Class != want {
			t.Fatalf("%s/%s class=%s, want %s", d.Item.ProjectID, d.Item.ScopeID, d.Class, want)
		}
	}
	if n := seenR4LiveEntries(s, seenV2Pid2); n != len(neighbor) {
		t.Fatalf("neighbour LRU entries=%d, want %d", n, len(neighbor))
	}
}

// F7 (commit): a shared write that completed in Redis but is still in flight
// when the project is erased must not refill the LRU.
func TestSeenF7CommitDuringEraseDoesNotRefill(t *testing.T) {
	for _, mode := range []string{"erase_project", "forget"} {
		t.Run(mode, func(t *testing.T) {
			env := newSeenV2Env(t)
			ctx := context.Background()
			items := seenV2Items(seenV2Pid)
			hook := newSeenR4ParkHook("hsetnx")
			s := env.hookedStore(SeenOptions{}, hook)
			done := make(chan struct{})
			go func() { s.Commit(ctx, items, SeenStamp{At: seenV2T0, Committer: seenV2TokA}); close(done) }()
			<-hook.reached // fields written in Redis, LRU merge pending
			if mode == "forget" {
				s.Forget(ctx, items)
			} else if _, err := s.EraseProject(ctx, seenV2Pid); err != nil {
				t.Fatal(err)
			}
			close(hook.release)
			<-done
			if n := seenR4LiveEntries(s, seenV2Pid); n != 0 {
				t.Fatalf("commit overlapping erasure refilled %d LRU entries", n)
			}
			if keys := seenR4ProjectKeys(env, seenV2Pid); len(keys) != 0 {
				t.Fatalf("erased project kept Redis keys %v", keys)
			}
			seenV2WantAll(t, "fresh check after erasure", s.Check(ctx, items, seenV2TokB), SeenNew)
		})
	}
}

// D5: a denied commit that moves a confirmed entry to a newer generation makes
// it an unconfirmed hint again: Redis still wins and nothing is promoted.
func TestSeenD5DeniedCommitDoesNotInheritConfirmation(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	var mu sync.Mutex
	admit := true
	s := env.store(SeenOptions{MemoryProbe: func(context.Context) (int64, int64, error) {
		mu.Lock()
		defer mu.Unlock()
		if admit {
			return 1 << 20, 128 << 20, nil
		}
		return 1 << 20, 1, nil
	}})
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA}) // admitted: confirmed at g
	env.advance(seenV2Rlen)
	mu.Lock()
	admit = false
	mu.Unlock()
	s.memValid = false
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokB})         // denied, generation g+1
	env.pod().Commit(ctx, item, SeenStamp{Committer: seenV2TokA}) // Redis winner at g+1
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("denied newer commit answered %s; Redis winner (committer A) means %s", got, SeenReuseOther)
	}
}
