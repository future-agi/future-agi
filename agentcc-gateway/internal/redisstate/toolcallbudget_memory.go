package redisstate

import (
	"container/list"
	"context"
	"errors"
	"hash/maphash"
	"sync"
	"time"
)

// ToolCallCounts is what the limits on MCP tool calls are counted on:
// ToolCallBudgetStore, which every gateway shares over Redis, or
// MemoryToolCallCounts, for the only gateway of an install without Redis.
type ToolCallCounts interface {
	Rate(ctx context.Context, limits []ToolCallLimit) (index int, retry int64, err error)
	Reserve(ctx context.Context, hold string, limits []ToolCallLimit, ttl time.Duration) (index int, remaining int64, err error)
	Finish(ctx context.Context, hold string, limits []ToolCallLimit, executed bool, ttl time.Duration) error
}

const (
	// maxMemoryRuns bounds the runs kept: past it, the run idle for longest is
	// forgotten and would start afresh.
	maxMemoryRuns = 100_000
	// memorySweepInterval is how often what has expired is removed.
	memorySweepInterval = time.Minute
	toolRateWindow      = time.Minute
)

// MemoryToolCallCounts counts in this process, by the rules of
// ToolCallBudgetStore. The counts end with the process, and no other gateway
// sees them.
type MemoryToolCallCounts struct {
	mu    sync.Mutex
	now   func() time.Time
	seed  maphash.Seed
	runs  map[string]*list.Element // *memoryRun by its counter key
	order *list.List               // the run used last is in front
	rates map[string]*memoryRate
	swept time.Time
	max   int
}

type memoryRun struct {
	key     string
	ends    time.Time
	calls   int64
	perTool map[string]int64
	// holds has every call of the run, by the hash of its hold id: true while
	// it runs, false once finished. A finished one still refuses a replay.
	holds map[uint64]bool
}

type memoryRate struct {
	calls int64
	ends  time.Time
}

func NewMemoryToolCallCounts() *MemoryToolCallCounts {
	return &MemoryToolCallCounts{
		now: time.Now, seed: maphash.MakeSeed(), max: maxMemoryRuns,
		runs: map[string]*list.Element{}, order: list.New(), rates: map[string]*memoryRate{},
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
	for _, limit := range limits {
		rate := m.rates[limit.Key]
		if rate == nil || !now.Before(rate.ends) {
			rate = &memoryRate{ends: now.Add(toolRateWindow)}
			m.rates[limit.Key] = rate
		}
		rate.calls++
	}
	return -1, 0, nil
}

// Reserve is ToolCallBudgetStore.Reserve.
func (m *MemoryToolCallCounts) Reserve(_ context.Context, hold string, limits []ToolCallLimit, ttl time.Duration) (index int, remaining int64, err error) {
	if len(limits) == 0 {
		return -1, 0, errors.New("tool limits require a run counter")
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.sweep()
	run := m.run(limits[0].Key, now)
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
	}
	run.holds[id] = false
	run.ends = now.Add(time.Duration(ttlSeconds(ttl)) * time.Second)
	m.order.MoveToFront(entry)
	return nil
}

// run is the live run counted under key, a fresh one when it has none.
func (m *MemoryToolCallCounts) run(key string, now time.Time) *memoryRun {
	if entry := m.runs[key]; entry != nil {
		if run := entry.Value.(*memoryRun); now.Before(run.ends) {
			m.order.MoveToFront(entry)
			return run
		}
		m.forget(entry)
	}
	for m.order.Len() >= m.max {
		m.forget(m.order.Back())
	}
	run := &memoryRun{key: key, perTool: map[string]int64{}, holds: map[uint64]bool{}}
	m.runs[key] = m.order.PushFront(run)
	return run
}

func (m *MemoryToolCallCounts) forget(entry *list.Element) {
	delete(m.runs, entry.Value.(*memoryRun).key)
	m.order.Remove(entry)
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
