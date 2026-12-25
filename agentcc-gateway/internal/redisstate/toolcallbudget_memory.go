package redisstate

import (
	"container/list"
	"context"
	"errors"
	"hash/maphash"
	"log/slog"
	"strings"
	"sync"
	"time"
)

// ToolCallCounts is what the limits on MCP tool calls are counted on:
// ToolCallBudgetStore, which every gateway shares over Redis, or
// MemoryToolCallCounts, for the only gateway of an install without Redis.
type ToolCallCounts interface {
	Rate(ctx context.Context, limits []ToolCallLimit) (index int, retry int64, err error)
	GiveBack(ctx context.Context, limits []ToolCallLimit) error
	Reserve(ctx context.Context, hold string, limits []ToolCallLimit, ttl time.Duration) (index int, remaining int64, err error)
	Finish(ctx context.Context, hold string, limits []ToolCallLimit, executed bool, ttl time.Duration) error
}

const (
	// maxMemoryRuns bounds the runs kept, not the calls of one run. Past it
	// makeRoom forgets a run, which then starts afresh.
	maxMemoryRuns = 100_000
	// memorySweepInterval is how often what has expired is removed, and the
	// least time between two warnings that a run was forgotten.
	memorySweepInterval = time.Minute
	toolRateWindow      = time.Minute
)

// MemoryToolCallCounts counts in this process, by the rules of
// ToolCallBudgetStore. The counts end with the process, and no other gateway
// sees them.
type MemoryToolCallCounts struct {
	mu     sync.Mutex
	now    func() time.Time
	seed   maphash.Seed
	runs   map[string]*list.Element // *memoryRun by its counter key
	orgs   map[string]*list.List    // the runs of each organization, the one used last in front
	rates  map[string]*memoryRate
	swept  time.Time
	warned time.Time
	max    int
	lost   int // unexpired runs forgotten since the last warning
}

type memoryRun struct {
	key     string
	org     string
	ends    time.Time
	calls   int64
	perTool map[string]int64
	// holds has every call of the run, by the hash of its hold id: true while
	// it runs, false once it was sent. A sent one still refuses a replay, and one
	// that was not sent leaves nothing.
	holds map[uint64]bool
}

type memoryRate struct {
	calls int64
	ends  time.Time
}

func NewMemoryToolCallCounts() *MemoryToolCallCounts {
	return &MemoryToolCallCounts{
		now: time.Now, seed: maphash.MakeSeed(), max: maxMemoryRuns,
		runs: map[string]*list.Element{}, orgs: map[string]*list.List{}, rates: map[string]*memoryRate{},
	}
}

// Rate adds the call to the current minute of every limit, or to none when one
// of them is full: index names the first full one, -1 when admitted.
func (m *MemoryToolCallCounts) Rate(_ context.Context, limits []ToolCallLimit) (index int, retry int64, err error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.sweep()
	for i, limit := range limits {
		rate := m.rates[limit.Key]
		if rate == nil || !now.Before(rate.ends) {
			rate = &memoryRate{}
		}
		if rate.calls >= limit.Limit {
			wait := rate.ends.Sub(now)
			return i, max(1, int64((wait+time.Second-1)/time.Second)), nil
		}
	}
	for i, limit := range limits {
		rate := m.rates[limit.Key]
		if rate == nil || !now.Before(rate.ends) {
			rate = &memoryRate{ends: now.Add(toolRateWindow)}
			m.rates[limit.Key] = rate
		}
		rate.calls++
		limits[i].ends = rate.ends.UnixNano()
	}
	return -1, 0, nil
}

// GiveBack is ToolCallBudgetStore.GiveBack.
func (m *MemoryToolCallCounts) GiveBack(_ context.Context, limits []ToolCallLimit) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.sweep()
	for _, limit := range limits {
		rate := m.rates[limit.Key]
		if rate != nil && now.Before(rate.ends) && rate.ends.UnixNano() == limit.ends && rate.calls > 0 {
			rate.calls--
		}
	}
	return nil
}

// Reserve is ToolCallBudgetStore.Reserve. A run is kept from its first admitted
// call on: refusals alone take no place from the runs that are counted.
func (m *MemoryToolCallCounts) Reserve(_ context.Context, hold string, limits []ToolCallLimit, ttl time.Duration) (index int, remaining int64, err error) {
	if len(limits) == 0 {
		return -1, 0, errors.New("tool limits require a run counter")
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.sweep()
	run := m.run(limits[0].Key, now)
	fresh := run == nil
	if fresh {
		run = &memoryRun{key: limits[0].Key, org: orgOfKey(limits[0].Key), perTool: map[string]int64{}, holds: map[uint64]bool{}}
	}
	run.ends = now.Add(time.Duration(ttlSeconds(ttl)) * time.Second)
	id := maphash.String(m.seed, hold)
	if _, used := run.holds[id]; used {
		return -2, 0, nil
	}
	remaining = -1
	for i, limit := range limits {
		used := run.calls
		if i > 0 {
			used = run.perTool[limit.Key]
		}
		if limit.Limit < 0 {
			continue
		}
		if used >= limit.Limit {
			return i, 0, nil
		}
		if left := limit.Limit - used - 1; remaining < 0 || left < remaining {
			remaining = left
		}
	}
	if fresh {
		m.keep(run, now)
	}
	run.calls++
	for _, limit := range limits[1:] {
		run.perTool[limit.Key]++
	}
	run.holds[id] = true
	return -1, remaining, nil
}

// Finish is ToolCallBudgetStore.Finish.
func (m *MemoryToolCallCounts) Finish(_ context.Context, hold string, limits []ToolCallLimit, executed bool, ttl time.Duration) error {
	if len(limits) == 0 {
		return errors.New("tool limits require a run counter")
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.sweep()
	entry := m.runs[limits[0].Key]
	if entry == nil {
		return nil
	}
	run := entry.Value.(*memoryRun)
	id := maphash.String(m.seed, hold)
	if !now.Before(run.ends) || !run.holds[id] {
		return nil
	}
	if !executed {
		run.calls = max(0, run.calls-1)
		for _, limit := range limits[1:] {
			run.perTool[limit.Key] = max(0, run.perTool[limit.Key]-1)
		}
		delete(run.holds, id)
	} else {
		run.holds[id] = false
	}
	run.ends = now.Add(time.Duration(ttlSeconds(ttl)) * time.Second)
	m.orgs[run.org].MoveToFront(entry)
	return nil
}

// run is the live run counted under key, nil when there is none.
func (m *MemoryToolCallCounts) run(key string, now time.Time) *memoryRun {
	entry := m.runs[key]
	if entry == nil {
		return nil
	}
	run := entry.Value.(*memoryRun)
	if !now.Before(run.ends) {
		m.forget(entry)
		return nil
	}
	m.orgs[run.org].MoveToFront(entry)
	return run
}

// keep stores a new run, in the place of another when all are taken.
func (m *MemoryToolCallCounts) keep(run *memoryRun, now time.Time) {
	for len(m.runs) >= m.max {
		m.makeRoom(run.org, now)
	}
	if m.orgs[run.org] == nil {
		m.orgs[run.org] = list.New()
	}
	m.runs[run.key] = m.orgs[run.org].PushFront(run)
}

// makeRoom forgets the longest idle run of the organization that keeps the most,
// and of org itself when none keeps more. So an organization within its share
// of the places loses none to the runs of another.
func (m *MemoryToolCallCounts) makeRoom(org string, now time.Time) {
	most := m.orgs[org]
	for _, runs := range m.orgs {
		if most == nil || runs.Len() > most.Len() {
			most = runs
		}
	}
	entry := most.Back()
	run := entry.Value.(*memoryRun)
	m.forget(entry)
	if !now.Before(run.ends) {
		return
	}
	m.lost++
	if now.Sub(m.warned) >= memorySweepInterval {
		slog.Warn("mcp tool limits: too many runs to count in memory; the longest idle run of the organization with the most runs starts its count again",
			"org_id", run.org, "kept_runs", m.max, "forgotten_since_last_warning", m.lost)
		m.warned, m.lost = now, 0
	}
}

func (m *MemoryToolCallCounts) forget(entry *list.Element) {
	run := entry.Value.(*memoryRun)
	delete(m.runs, run.key)
	m.orgs[run.org].Remove(entry)
	if m.orgs[run.org].Len() == 0 {
		delete(m.orgs, run.org)
	}
}

// orgOfKey is the organization in a counter key, its Redis Cluster hash tag:
// mtb:{<org>}:<scope>:calls. Keys without one share the places of "".
func orgOfKey(key string) string {
	_, rest, _ := strings.Cut(key, "{")
	org, _, found := strings.Cut(rest, "}")
	if !found {
		return ""
	}
	return org
}

// sweep removes what has expired, at most once a memorySweepInterval, and
// returns the time now.
func (m *MemoryToolCallCounts) sweep() time.Time {
	now := m.now()
	if now.Sub(m.swept) < memorySweepInterval {
		return now
	}
	m.swept = now
	for _, entry := range m.runs {
		if !now.Before(entry.Value.(*memoryRun).ends) {
			m.forget(entry)
		}
	}
	for key, rate := range m.rates {
		if !now.Before(rate.ends) {
			delete(m.rates, key)
		}
	}
	return now
}
