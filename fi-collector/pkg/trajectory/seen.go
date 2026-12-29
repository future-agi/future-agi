package trajectory

import (
	"container/list"
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/v9"
)

// Item is one content-addressed entry destined for ClickHouse `trajectory_items`.
type Item struct {
	ProjectID string
	ScopeID   string
	ItemHash  string // 32-char lowercase hex
	ItemType  string // message | tool_call | tool_result | reasoning | tool_def | raw
	Role      string
	Content   string // verbatim original JSON
	// Commit is how the seen store records the item once its trajectory_items
	// insert has committed (MarkCommitted, MarkCommittedAt). It is not written
	// to ClickHouse. Batch keeps the first occurrence of an item, and with it
	// that occurrence's Commit. The zero value is a plain commit by
	// SeenAnyCommitter.
	Commit ItemCommit
}

// ItemCommit is the seen-store commit record an Item carries from the check
// that classified it to the commit after its trajectory_items insert.
// SeenCheck.CommitItems fills it in.
type ItemCommit struct {
	// Committer is SeenCommitterToken(billing key); "" means SeenAnyCommitter.
	Committer string
	// Refresh marks an item classed SeenRefresh: it is stored with "|r" so a
	// re-poll by the same committer is classed SeenRefresh again.
	Refresh bool
	// Unbilled marks an item whose request's usage event is known to be a
	// duplicate (its bytes are never billed). Such a commit records nothing,
	// so the next request that sends the item is billed for it.
	Unbilled bool
}

// Key uniquely identifies an item inside trajectory_items.
type ItemKey struct {
	ProjectID string
	ScopeID   string
	ItemHash  string
}

func (it Item) Key() ItemKey {
	return ItemKey{ProjectID: it.ProjectID, ScopeID: it.ScopeID, ItemHash: it.ItemHash}
}

// ToRow converts the Item to the JSONEachRow map matching schema 040_trajectory_items.sql.
func (it Item) ToRow(now time.Time) map[string]any {
	return map[string]any{
		"project_id":   it.ProjectID,
		"scope_id":     it.ScopeID,
		"item_hash":    it.ItemHash,
		"item_type":    it.ItemType,
		"role":         it.Role,
		"content":      it.Content,
		"persisted_at": now.UTC().Format("2006-01-02 15:04:05.000000"),
	}
}

// Seen store v2.
//
// Redis layout (one format for reuse age, committer and store epoch):
//
//	traj:seen:v2:{project}:{storeEpoch}:{scope}[:r{generationSeconds}]:{gen} HASH item_hash -> value
//
// gen = floor(unix(persisted_at) / R) with R = max_reuse_age / 2, so a key
// holds the items committed during one R-long generation. value is the
// committer token (first 16 hex of sha1(billing key), or "*" for requests
// without a single billing key), plus "|r" when the commit was a refresh.
// Only absent fields are written, so the first committer of a generation
// always wins. Reservation precedes the atomic field writes and EXPIREAT, so each key expires
// at (gen+4)*R + 1h and no read ever touches a TTL: every entry has a hard age
// bound. A commit whose usage event is a known duplicate (unbilled) records
// nothing.
//
// Classification of an item against the generations g (now) .. g-3:
//
//	ReuseOther  hit in g or g-1 by another committer or by "*": credited, not written
//	ReuseSelf   hit in g or g-1 by the same committer: billed as new, not written
//	            (so the same request sent again bills the same amount in either order)
//	Refresh     hit only in g-2 or g-3: a fresh copy is written and credited;
//	            a same-committer hit whose value carries "|r" is classed Refresh again
//	            (credited, not rewritten), so a re-poll of a refresh bills the same
//	New         no hit (missing or expired); a Redis error is New
//
// A copy reused at time t was recorded in generation g-1 or later, so its
// recorded commit time is newer than t - max_reuse_age. Callers pass the
// persisted_at stamp of the copy (MarkCommittedAt) so the recorded time is the
// stored one. The store epoch (Redis key traj:epoch) lets an operator
// invalidate every pod's seen state at once after a ClickHouse restore; while
// the epoch cannot be read nothing is reused. Legacy traj:seen:<project>:<scope>
// SETs are ignored.

const (
	// SeenAnyCommitter is the committer token for requests without a single
	// billing key (multi-trace requests) and for requests that are not billed
	// on stored bytes. A hit committed by "*" is always credited to the next
	// request, and a "*" caller never gets ReuseSelf.
	SeenAnyCommitter = "*"

	// SeenDefaultReuseAge is the default bound on how old a reused item copy may be.
	SeenDefaultReuseAge = 24 * time.Hour
	// SeenMinReuseAge and SeenMaxReuseAge bound the configurable reuse age.
	// The lifecycle GC relies on the upper bound (see SeenContractKey).
	SeenMinReuseAge = time.Hour
	SeenMaxReuseAge = 48 * time.Hour

	// SeenEpochKey holds the store epoch. Changing it invalidates every pod's
	// pod-local and Redis seen state within seenEpochCacheTTL.
	SeenEpochKey = "traj:epoch"

	// SeenContractKey is a HASH written by every collector that runs with the
	// store active (SeenStore.Run): field = writer id, value = SeenContract
	// JSON with the store's reuse age and the write time. Its presence tells
	// the lifecycle GC that the v2 bounded-reuse contract is in force. The key
	// expires SeenContractTTL after the last write; each writer refreshes its
	// field every SeenContractRefresh, removes fields whose written_at is older
	// than SeenContractTTL, and removes its own field on shutdown. It is never
	// written as a side effect of a check or a commit.
	SeenContractKey     = "traj:contract:v2"
	SeenContractTTL     = 24 * time.Hour
	SeenContractRefresh = time.Hour

	// SeenStoreIDKey holds a random id of the Redis the seen store lives on
	// (SET NX, no TTL). SeenStoreLocationKey is a HASH on the collector's own
	// Redis (FI_AUTH_REDIS_ADDR, SeenStore.PublishLocationTo): field = writer
	// id, value = SeenLocation JSON naming that id (or "" when the id could
	// not be read), stamped with that Redis's TIME, written every
	// SeenLocationRefresh and removed on shutdown. SeenStoreLastKey, on the
	// same Redis with no TTL, keeps the last id a collector named, so it
	// outlives a shutdown. The backend's trajectory_seen_reset and
	// trajectory_store_gate compare them with the id on the Redis they act
	// on, so neither acts on a seen store the collectors do not use, running
	// or stopped. No address is written.
	SeenStoreIDKey       = "traj:store:id"
	SeenStoreLocationKey = "traj:store:location"
	SeenStoreLastKey     = "traj:store:last"
	SeenLocationRefresh  = time.Minute

	// SeenDefaultRedisMaxFraction reserves at most this share of maxmemory
	// for shared seen data. Unrelated keys do not consume the store budget.
	SeenDefaultRedisMaxFraction = 0.7

	// SeenDefaultRedisStopFraction is the share of Redis maxmemory above which
	// the store refuses its own writes whatever its reservations show. The
	// store shares a noeviction instance with the usage stream and metering,
	// and dedup must never be what pushes their writes into OOM. Above it,
	// new items are not recorded in the shared store, so other pods write and
	// bill them as new; entries shared earlier are still read and reused,
	// except that an entry due for a refresh (newest shared generation two or
	// three back) cannot be refreshed, so it is re-written (credited, not
	// billed) on every request on every pod until it ages out. It
	// never blocks or fails a usage or metering write. It has no effect while
	// Redis reports maxmemory 0. Matches DefaultSeenRedisStopPercent.
	SeenDefaultRedisStopFraction = 0.9

	seenKeyPrefix      = "traj:seen:v2:"
	seenLegacyPrefix   = "traj:seen:"
	seenFlagRefresh    = "r"
	seenEpochCacheTTL  = 5 * time.Second
	seenEpochRetry     = time.Second
	seenMemProbeTTL    = 10 * time.Second
	seenMemProbeMaxAge = 2 * seenMemProbeTTL
	seenKeySlack       = time.Hour
	seenRedisTimeout   = 500 * time.Millisecond
	seenLogInterval    = 30 * time.Second
	seenScanCount      = 1000
	seenLocalEpoch     = "local"
	seenProbeProjectID = "00000000-0000-0000-0000-000000000000"
	seenContractVer    = 2
)

// SeenClass is the classification of one item by SeenStore.Check.
type SeenClass uint8

const (
	SeenNew SeenClass = iota
	SeenReuseOther
	SeenReuseSelf
	SeenRefresh
	// SeenDuplicate is a repeat of an earlier item in the same Check call.
	SeenDuplicate
)

func (c SeenClass) String() string {
	switch c {
	case SeenNew:
		return "new"
	case SeenReuseOther:
		return "reuse_other"
	case SeenReuseSelf:
		return "reuse_self"
	case SeenRefresh:
		return "refresh"
	case SeenDuplicate:
		return "duplicate"
	default:
		return "unknown"
	}
}

// SeenDecision is the classification of one input item.
type SeenDecision struct {
	Item  Item
	Class SeenClass
	// Write reports whether the item must be written to trajectory_items.
	Write bool
}

// SeenCheck is the result of SeenStore.Check, one decision per input item in
// input order.
type SeenCheck struct {
	Decisions []SeenDecision
	// RedisFailed reports that at least one Redis read failed and its items
	// were classed New (fail open).
	RedisFailed bool
	// EpochUnknown reports that the store epoch could not be read, so nothing
	// was reused in this check.
	EpochUnknown bool
	// committer is the normalized committer token the check classified for.
	committer string
}

// Write returns the items that must be written to trajectory_items (New and
// Refresh decisions that need a fresh copy), each once, as they were passed
// to Check.
func (c SeenCheck) Write() []Item {
	out := make([]Item, 0, len(c.Decisions))
	for _, d := range c.Decisions {
		if d.Write {
			out = append(out, d.Item)
		}
	}
	return out
}

// CommitItems returns Write() with each item's Commit filled in for the
// committer the check classified for (Refresh decisions carry Refresh). The
// items can travel in a Batch and be committed with MarkCommittedAt once the
// trajectory_items insert has committed. Set Commit.Unbilled on them before
// that commit if the request's usage event turns out to be a duplicate.
func (c SeenCheck) CommitItems() []Item {
	committer := c.committer
	if committer == "" {
		committer = SeenAnyCommitter
	}
	out := make([]Item, 0, len(c.Decisions))
	for _, d := range c.Decisions {
		if d.Write {
			it := d.Item
			it.Commit = ItemCommit{Committer: committer, Refresh: d.Class == SeenRefresh}
			out = append(out, it)
		}
	}
	return out
}

// Count returns how many decisions have class cl.
func (c SeenCheck) Count(cl SeenClass) int {
	n := 0
	for _, d := range c.Decisions {
		if d.Class == cl {
			n++
		}
	}
	return n
}

// Bytes returns the content bytes of the decisions with class cl.
func (c SeenCheck) Bytes(cl SeenClass) int64 {
	var n int64
	for _, d := range c.Decisions {
		if d.Class == cl {
			n += int64(len(d.Item.Content))
		}
	}
	return n
}

// BilledItemBytes is the item content billed to this request: New plus
// ReuseSelf (a re-poll of the same billing key bills what the first poll did).
func (c SeenCheck) BilledItemBytes() int64 {
	return c.Bytes(SeenNew) + c.Bytes(SeenReuseSelf)
}

// CreditedItemBytes is the item content not billed to this request.
func (c SeenCheck) CreditedItemBytes() int64 {
	return c.Bytes(SeenReuseOther) + c.Bytes(SeenRefresh) + c.Bytes(SeenDuplicate)
}

// SeenStamp describes one commit.
type SeenStamp struct {
	// Committer is SeenCommitterToken(billing key), or SeenAnyCommitter.
	Committer string
	// At is the persisted_at stamp written to trajectory_items for these
	// items; it decides the generation. Zero means now.
	At time.Time
	// Unbilled marks a commit whose usage event is known to be a duplicate
	// event_id (its bytes will not be billed). Nothing is recorded for it.
	Unbilled bool
}

// SeenCommitterToken returns the committer token for a billing key: the
// first 16 hex chars of sha1(key), or SeenAnyCommitter for an empty key.
func SeenCommitterToken(billingKey string) string {
	if billingKey == "" {
		return SeenAnyCommitter
	}
	sum := sha1.Sum([]byte(billingKey))
	return hex.EncodeToString(sum[:])[:16]
}

// SeenOptions configures NewSeenStoreWithOptions.
type SeenOptions struct {
	// LRUSize caps the pod-local cache (0 -> DefaultLRUSize).
	LRUSize int
	// MaxReuseAge bounds the age of a reused copy (0 -> SeenDefaultReuseAge,
	// clamped to [SeenMinReuseAge, SeenMaxReuseAge]).
	MaxReuseAge time.Duration
	// ProjectMaxReuseAge overrides MaxReuseAge for the __project__ scope
	// (0 -> MaxReuseAge; same clamp).
	ProjectMaxReuseAge time.Duration
	// RedisMaxBytes optionally caps seen-store reservations in bytes.
	RedisMaxBytes int64
	// RedisMaxFraction also caps reservations at this share of Redis maxmemory
	// (0 -> default; negative disables the fractional cap).
	RedisMaxFraction float64
	// RedisStopFraction refuses the store's own writes while Redis used_memory
	// (the whole instance) is above this share of maxmemory (outside (0, 1) ->
	// SeenDefaultRedisStopFraction). It has no effect while maxmemory is 0.
	// It is independent of RedisMaxFraction and of the reservations.
	RedisStopFraction float64
	// MemoryProbe supplies validated INFO samples (including eviction policy).
	// The default probe validates policy and both numeric fields. used_memory
	// is never seen-store occupancy; it decides only the instance stop
	// (RedisStopFraction), from the same cached sample.
	MemoryProbe func(ctx context.Context) (used, maxBytes int64, err error)
	// Logger receives rate-limited trajectory_seen_* events (nil -> slog.Default()).
	Logger *slog.Logger
	// Now is the store clock (nil -> time.Now). It decides generations.
	Now func() time.Time
	// WriterID names this collector in SeenContractKey (empty -> host name).
	WriterID string
}

// SeenStats are cumulative counters for health reporting. BudgetSkips counts
// every refused shared write, whatever the reason. InstanceMemStops counts the
// subset refused because Redis used_memory was above the instance stop
// (SeenOptions.RedisStopFraction): while it grows, dedup is in pass-through.
type SeenStats struct {
	// RedisOps counts the store's Redis round trips that can fail open
	// (epoch reads, per-scope lookups, commits, forgets, contract writes):
	// the denominator of RedisErrors.
	RedisOps          uint64 `json:"redis_ops"`
	RedisErrors       uint64 `json:"redis_errors"`
	BudgetSkips       uint64 `json:"budget_skips"`
	InstanceMemStops  uint64 `json:"instance_mem_stops"`
	MemProbeErrors    uint64 `json:"mem_probe_errors"`
	EpochUnavailable  uint64 `json:"epoch_unavailable"`
	InvalidCommitters uint64 `json:"invalid_committers"`
}

type lruEntry struct {
	key        ItemKey
	gen        int64  // generation of the newest known commit (never "now" on a read)
	value      string // committer value of that commit
	storeEpoch string
	projEpoch  uint32
	// confirmed is false when the shared Redis admission was denied. Such an
	// entry remains a local, unconfirmed hint, but Redis must win if it has state.
	confirmed bool
	// unconf is this entry's element in SeenStore.unconf while it is
	// unconfirmed, nil while it is confirmed. setConfirmedLocked maintains it.
	unconf *list.Element
}

// SeenStore provides 2-tier (pod-local LRU + optional shared Redis) seen
// state for trajectory items. rdb == nil gives an LRU-only store. Redis lookup
// errors fail open: the affected items are classed New and written again.
// Shared seen writes require a usable memory sample when a budget is enabled.
type SeenStore struct {
	rdb      *redis.Client
	location *redis.Client // the collector's Redis, for SeenStoreLocationKey
	rSession time.Duration // generation length for session/trace scopes
	rProject time.Duration // generation length for __project__
	nowFn    func() time.Time
	log      *slog.Logger
	writerID string

	memProbe func(ctx context.Context) (used, maxBytes int64, err error)
	maxBytes int64
	maxFrac  float64
	stopFrac float64

	mu        sync.Mutex
	cap       int
	ll        *list.List
	entries   map[ItemKey]*list.Element
	projEpoch map[string]uint32
	projCount map[string]int
	// projFence changes whenever a project's seen state is erased or
	// forgotten (InvalidateProject, EraseProject, Forget). A Redis read or
	// shared write that started before the change must not refill the LRU.
	projFence map[string]uint64

	// unconf links the unconfirmed entries only, in the same recency order
	// they have in ll (front = most recent). Its values are the entries' ll
	// elements, so eviction finds the least recently used unconfirmed entry
	// in O(1) instead of walking ll.
	unconf *list.List
	// evictVisits counts every list node examined while choosing an eviction
	// victim; it is bumped at each examination inside the selection, so any
	// walk added there must count each node it reads. Tests read it to check
	// that each eviction costs O(1).
	evictVisits uint64

	epochGate   chan struct{}
	epoch       string
	epochKnown  bool
	epochAt     time.Time
	epochFailed bool
	epochFailAt time.Time

	memGate   chan struct{} // bounds the wait for another caller refreshing INFO
	memCap    int64
	memAt     time.Time // start of the latest probe, successful or not
	memValid  bool      // at least one probe attempted
	memReason string    // empty only for a usable, under-budget probe result

	logMu   sync.Mutex
	lastLog map[string]time.Time

	redisOps    atomic.Uint64
	redisErr    atomic.Uint64
	budgetSkips atomic.Uint64
	memStops    atomic.Uint64
	probeErrs   atomic.Uint64
	epochUnav   atomic.Uint64
	badCommit   atomic.Uint64
}

// NewSeenStore keeps the original constructor. sessionTTL and projectTTL are
// now the reuse ages of the session and __project__ scopes, clamped to
// [SeenMinReuseAge, SeenMaxReuseAge] (so the old 7-day project default becomes
// 48h). rdb may be nil (local-only mode).
func NewSeenStore(rdb *redis.Client, lruCap int, sessionTTL, projectTTL time.Duration) *SeenStore {
	if sessionTTL <= 0 {
		sessionTTL = DefaultSessionTTL
	}
	if projectTTL <= 0 {
		projectTTL = DefaultProjectTTL
	}
	return NewSeenStoreWithOptions(rdb, SeenOptions{
		LRUSize:            lruCap,
		MaxReuseAge:        sessionTTL,
		ProjectMaxReuseAge: projectTTL,
	})
}

// NewSeenStoreWithOptions creates a seen store v2. rdb may be nil (LRU only).
func NewSeenStoreWithOptions(rdb *redis.Client, opts SeenOptions) *SeenStore {
	lruCap := opts.LRUSize
	if lruCap <= 0 {
		lruCap = DefaultLRUSize
	}
	sessAge := clampSeenReuseAge(opts.MaxReuseAge)
	projAge := sessAge
	if opts.ProjectMaxReuseAge > 0 {
		projAge = clampSeenReuseAge(opts.ProjectMaxReuseAge)
	}
	maxBytes := opts.RedisMaxBytes
	if maxBytes < 0 {
		maxBytes = 0
	}
	maxFrac := opts.RedisMaxFraction
	if maxFrac == 0 {
		maxFrac = SeenDefaultRedisMaxFraction
	}
	stopFrac := opts.RedisStopFraction
	if !(stopFrac > 0 && stopFrac < 1) {
		// Zero, negative, NaN and >= 1 all mean the default: there is no
		// setting that turns the instance stop off.
		stopFrac = SeenDefaultRedisStopFraction
	}
	logger := opts.Logger
	if logger == nil {
		logger = slog.Default()
	}
	nowFn := opts.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	writerID := strings.TrimSpace(opts.WriterID)
	if writerID == "" {
		writerID = defaultSeenWriterID()
	}
	s := &SeenStore{
		rdb:       rdb,
		rSession:  seenGenLength(sessAge),
		rProject:  seenGenLength(projAge),
		nowFn:     nowFn,
		log:       logger,
		writerID:  writerID,
		memProbe:  opts.MemoryProbe,
		memGate:   make(chan struct{}, 1),
		epochGate: make(chan struct{}, 1),
		maxBytes:  maxBytes,
		maxFrac:   maxFrac,
		stopFrac:  stopFrac,
		cap:       lruCap,
		ll:        list.New(),
		entries:   make(map[ItemKey]*list.Element, min(lruCap, 4096)),
		projEpoch: make(map[string]uint32),
		projCount: make(map[string]int),
		projFence: make(map[string]uint64),
		unconf:    list.New(),
		lastLog:   make(map[string]time.Time),
	}
	if s.memProbe == nil && rdb != nil {
		s.memProbe = func(ctx context.Context) (int64, int64, error) {
			client := s.probeClient(ctx)
			defer client.Close()
			return redisInfoMemory(ctx, client)
		}
	}
	return s
}

func defaultSeenWriterID() string {
	if h, err := os.Hostname(); err == nil && strings.TrimSpace(h) != "" {
		return strings.TrimSpace(h)
	}
	var b [6]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "collector-" + strconv.FormatInt(time.Now().UnixNano(), 16)
	}
	return "collector-" + hex.EncodeToString(b[:])
}

func clampSeenReuseAge(d time.Duration) time.Duration {
	if d <= 0 {
		d = SeenDefaultReuseAge
	}
	if d < SeenMinReuseAge {
		d = SeenMinReuseAge
	}
	if d > SeenMaxReuseAge {
		d = SeenMaxReuseAge
	}
	return d
}

// seenGenLength returns R = age/2 rounded down to whole seconds.
func seenGenLength(age time.Duration) time.Duration {
	return (age / 2).Truncate(time.Second)
}

func seenGen(t time.Time, r time.Duration) int64 {
	return t.Unix() / int64(r/time.Second)
}

func (s *SeenStore) now() time.Time {
	if s.nowFn != nil {
		return s.nowFn()
	}
	return time.Now()
}

func (s *SeenStore) genLen(scopeID string) time.Duration {
	if scopeID == ProjectScopeID {
		return s.rProject
	}
	return s.rSession
}

// MaxReuseAge returns the largest reuse age the store enforces (both scopes).
func (s *SeenStore) MaxReuseAge() time.Duration {
	return 2 * max(s.rSession, s.rProject)
}

// SeenKey returns the Redis key for one generation of the default (12-hour)
// generation length. It remains exported for diagnostics and compatibility;
// store operations use seenKey so different configuration epochs cannot alias.
func SeenKey(projectID, storeEpoch, scopeID string, gen int64) string {
	return seenKey(projectID, storeEpoch, scopeID, gen, 12*time.Hour)
}

// canonicalProjectUUID validates and normalizes a 36-character hyphenated UUID
// (8-4-4-4-12 lowercase hex). Non-UUID strings (including empty strings,
// unhyphenated hex, or colon-delimited values) are rejected.
func canonicalProjectUUID(id string) (string, bool) {
	if len(id) != 36 {
		return "", false
	}
	if id[8] != '-' || id[13] != '-' || id[18] != '-' || id[23] != '-' {
		return "", false
	}
	upper := false
	for i := 0; i < 36; i++ {
		if i == 8 || i == 13 || i == 18 || i == 23 {
			continue
		}
		c := id[i]
		switch {
		case c >= '0' && c <= '9', c >= 'a' && c <= 'f':
		case c >= 'A' && c <= 'F':
			upper = true
		default:
			return "", false
		}
	}
	if !upper {
		return id, true
	}
	return strings.ToLower(id), true
}

// seenKey includes the generation length in the namespace. A numeric generation
// is not portable across collectors configured with different reuse windows.
// Returns "" if projectID is not a canonical UUID.
func seenKey(projectID, storeEpoch, scopeID string, gen int64, r time.Duration) string {
	canonical, ok := canonicalProjectUUID(projectID)
	if !ok {
		return ""
	}
	// Preserve the established namespace for the default generation length;
	// non-default configurations get an explicit length component so their
	// numeric generations cannot alias.
	if r == 12*time.Hour {
		return seenKeyPrefix + canonical + ":" + storeEpoch + ":" + scopeID + ":" + strconv.FormatInt(gen, 10)
	}
	return seenKeyPrefix + canonical + ":" + storeEpoch + ":" + scopeID + ":r" + strconv.FormatInt(int64(r/time.Second), 10) + ":" + strconv.FormatInt(gen, 10)
}

func seenExpireAt(gen int64, r time.Duration) time.Time {
	return time.Unix((gen+4)*int64(r/time.Second), 0).Add(seenKeySlack)
}

func seenValue(committer string, refresh bool) string {
	if refresh {
		return committer + "|" + seenFlagRefresh
	}
	return committer
}

func parseSeenValue(v string) (committer string, refresh bool) {
	parts := strings.Split(v, "|")
	committer = parts[0]
	for _, f := range parts[1:] {
		if f == seenFlagRefresh {
			refresh = true
		}
	}
	return committer, refresh
}

// normalizeCommitter maps "" to SeenAnyCommitter. A token that is not a
// valid committer (it contains "|") is also treated as SeenAnyCommitter, so
// that caller is always credited and never ReuseSelf; that is counted and
// logged because it means the caller passed something other than
// SeenCommitterToken output.
func (s *SeenStore) normalizeCommitter(c string) string {
	c = strings.TrimSpace(c)
	if c == "" {
		return SeenAnyCommitter
	}
	if strings.Contains(c, "|") {
		s.badCommit.Add(1)
		s.logRateLimited("committer", slog.LevelWarn, "trajectory_seen_invalid_committer",
			"reason", "token contains '|'", "len", len(c))
		return SeenAnyCommitter
	}
	return c
}

// classifySeen classifies one item from its hits in the reuse window
// (generations g, g-1) and the refresh window (g-2, g-3).
func classifySeen(caller string, recent, older []string) (cl SeenClass, write bool) {
	if len(recent) > 0 {
		selfRefresh, selfPlain := false, false
		for _, v := range recent {
			c, refresh := parseSeenValue(v)
			if caller != SeenAnyCommitter && c == caller {
				if refresh {
					selfRefresh = true
				} else {
					selfPlain = true
				}
			}
		}
		switch {
		case selfPlain:
			return SeenReuseSelf, false
		case selfRefresh:
			return SeenRefresh, false
		default:
			return SeenReuseOther, false
		}
	}
	if len(older) > 0 {
		return SeenRefresh, true
	}
	return SeenNew, true
}

// epochState returns the store epoch and whether seen state may be used for
// reuse right now.
//   - rdb == nil: ("local", true).
//   - epoch read (or cached for 5 s): (epoch, true).
//   - unreadable (never read since start, or not now): ("", false). Nothing is
//     reused and nothing is recorded, as SS-1 requires: a pod that has not
//     seen the current epoch cannot know whether its LRU is still valid.
func (s *SeenStore) epochState(ctx context.Context) (epoch string, ok bool) {
	if s.rdb == nil {
		return seenLocalEpoch, true
	}
	rctx, cancel := context.WithTimeout(ctx, seenRedisTimeout)
	defer cancel()
	select {
	case s.epochGate <- struct{}{}:
		defer func() { <-s.epochGate }()
	case <-rctx.Done():
		return "", false
	}
	if rctx.Err() != nil {
		return "", false
	}
	now := s.now()
	if s.epochKnown && !s.epochFailed && now.Sub(s.epochAt) < seenEpochCacheTTL && !now.Before(s.epochAt) {
		return s.epoch, true
	}
	if s.epochFailed && now.Sub(s.epochFailAt) < seenEpochRetry && !now.Before(s.epochFailAt) {
		return "", false
	}
	client := s.probeClient(rctx)
	defer client.Close()
	s.redisOps.Add(1)
	pipe := client.Pipeline()
	// Only an entirely new epoch AND accounting namespace may bootstrap
	// empty reservations. Losing accounting alone must never mint headroom.
	candidate := newSeenEpoch()
	pipe.MSetNX(rctx, SeenEpochKey, candidate, seenBudgetKey, "1;", seenBudgetWitness, "0")
	pipe.SetNX(rctx, SeenEpochKey, candidate, 0)
	get := pipe.Get(rctx, SeenEpochKey)
	_, err := pipe.Exec(rctx)
	v := ""
	if err == nil {
		v, err = get.Result()
	}
	if err == nil {
		err = rctx.Err()
	}
	if err == nil && v == "" {
		err = errors.New("empty store epoch")
	}
	if err != nil {
		s.epochFailed = true
		s.epochFailAt = now
		s.epochUnav.Add(1)
		s.redisErr.Add(1)
		s.logRateLimited("epoch", slog.LevelWarn, "trajectory_seen_redis_error",
			"op", "epoch", "err", err.Error(), "epoch_known", s.epochKnown)
		return "", false
	}
	s.epoch = v
	s.epochKnown = true
	s.epochAt = now
	s.epochFailed = false
	return v, true
}

func newSeenEpoch() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return strconv.FormatInt(time.Now().UnixNano(), 16)
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	h := hex.EncodeToString(b[:])
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:32]
}

// liveEntryLocked returns the LRU element for k if it belongs to the current
// store epoch and project epoch.
func (s *SeenStore) liveEntryLocked(k ItemKey, epoch string) (*list.Element, *lruEntry) {
	elem, ok := s.entries[k]
	if !ok {
		return nil, nil
	}
	ent := elem.Value.(*lruEntry)
	if ent.storeEpoch != epoch || ent.projEpoch != s.projEpoch[k.ProjectID] {
		return nil, nil
	}
	return elem, ent
}

// Check classifies items for a request whose committer token is committer.
// It is read-only against the seen state: it never writes an item and never
// touches a TTL (it may create the store epoch key once). Callers commit
// (CommitChecked, or CommitItems + MarkCommittedAt) only after
// trajectory_items has durably committed.
func (s *SeenStore) Check(ctx context.Context, items []Item, committer string) SeenCheck {
	res := SeenCheck{Decisions: make([]SeenDecision, len(items)), committer: SeenAnyCommitter}
	if s == nil || len(items) == 0 {
		for i, it := range items {
			res.Decisions[i] = SeenDecision{Item: it, Class: SeenNew, Write: true}
		}
		return res
	}
	caller := s.normalizeCommitter(committer)
	res.committer = caller
	epoch, ok := s.epochState(ctx)
	if !ok {
		res.EpochUnknown = true
		res.RedisFailed = true
	}
	lruAuthoritative := s.rdb == nil
	now := s.now()

	inSlice := make(map[ItemKey]struct{}, len(items))
	var misses []int
	fence := make(map[string]uint64)
	s.mu.Lock()
	for i, it := range items {
		d := &res.Decisions[i]
		canonical, validPID := canonicalProjectUUID(it.ProjectID)
		if !validPID {
			d.Item = it
			d.Class, d.Write = SeenNew, true
			continue
		}
		it.ProjectID = canonical
		d.Item = it
		k := it.Key()
		if _, dup := inSlice[k]; dup {
			d.Class = SeenDuplicate
			continue
		}
		inSlice[k] = struct{}{}
		if !ok {
			d.Class, d.Write = SeenNew, true
			continue
		}
		if elem, ent := s.liveEntryLocked(k, epoch); ent != nil {
			g := seenGen(now, s.genLen(k.ScopeID))
			// A denied shared admission is only a local fallback hint.
			// Read Redis before using it so a remote winner always wins.
			if !ent.confirmed && s.rdb != nil {
				misses = append(misses, i)
				continue
			}
			switch {
			case ent.gen >= g-1:
				s.touchLocked(elem)
				d.Class, d.Write = classifySeen(caller, []string{ent.value}, nil)
				continue
			case ent.gen >= g-3 && lruAuthoritative:
				s.touchLocked(elem)
				d.Class, d.Write = classifySeen(caller, nil, []string{ent.value})
				continue
			}
		}
		if lruAuthoritative {
			d.Class, d.Write = SeenNew, true
			continue
		}
		misses = append(misses, i)
	}
	for _, i := range misses {
		pid, _ := canonicalProjectUUID(items[i].ProjectID)
		fence[pid] = s.projFence[pid]
	}
	s.mu.Unlock()
	if len(misses) == 0 {
		return res
	}

	type scopeKey struct{ projectID, scopeID string }
	groups := make(map[scopeKey][]int)
	order := make([]scopeKey, 0)
	for _, i := range misses {
		it := items[i]
		pid, _ := canonicalProjectUUID(it.ProjectID)
		sk := scopeKey{pid, it.ScopeID}
		if _, ok := groups[sk]; !ok {
			order = append(order, sk)
		}
		groups[sk] = append(groups[sk], i)
	}

	rctx, cancel := context.WithTimeout(ctx, seenRedisTimeout)
	defer cancel()
	pipe := s.rdb.Pipeline()
	cmds := make([][4]*redis.SliceCmd, len(order))
	gens := make([]int64, len(order))
	for gi, sk := range order {
		idx := groups[sk]
		fields := make([]string, len(idx))
		for j, i := range idx {
			fields[j] = items[i].ItemHash
		}
		g := seenGen(now, s.genLen(sk.scopeID))
		gens[gi] = g
		for back := 0; back < 4; back++ {
			cmds[gi][back] = pipe.HMGet(rctx, seenKey(sk.projectID, epoch, sk.scopeID, g-int64(back), s.genLen(sk.scopeID)), fields...)
		}
	}
	_, pipeErr := pipe.Exec(rctx)
	s.redisOps.Add(uint64(len(order)))

	s.mu.Lock()
	defer s.mu.Unlock()
	for gi, sk := range order {
		idx := groups[sk]
		var vals [4][]any
		failed := false
		for back := 0; back < 4; back++ {
			v, err := cmds[gi][back].Result()
			if err != nil || len(v) != len(idx) {
				failed = true
				if err == nil {
					err = errors.New("short HMGET reply")
				}
				if pipeErr == nil {
					pipeErr = err
				}
				break
			}
			vals[back] = v
		}
		if failed {
			s.redisErr.Add(1)
			res.RedisFailed = true
			s.logRateLimited("read", slog.LevelWarn, "trajectory_seen_redis_error", "op", "hmget", "err", pipeErr.Error())
			for _, i := range idx {
				res.Decisions[i].Class, res.Decisions[i].Write = SeenNew, true
			}
			continue
		}
		if s.projFence[sk.projectID] != fence[sk.projectID] {
			// The project was erased or forgotten while this read was in
			// flight: its reply predates the erasure. Reuse nothing and do
			// not refill the LRU from it.
			for _, i := range idx {
				res.Decisions[i].Class, res.Decisions[i].Write = SeenNew, true
			}
			continue
		}
		for j, i := range idx {
			var recent, older []string
			newestGen, newestVal, hit := int64(0), "", false
			for back := 0; back < 4; back++ {
				str, ok := vals[back][j].(string)
				if !ok || str == "" {
					continue
				}
				if !hit {
					newestGen, newestVal, hit = gens[gi]-int64(back), str, true
				}
				if back < 2 {
					recent = append(recent, str)
				} else {
					older = append(older, str)
				}
			}
			d := &res.Decisions[i]
			if !hit {
				// Redis had no state: a denied local entry may classify the
				// item, but it is never promoted without fresh admission.
				if elem, ent := s.liveEntryLocked(d.Item.Key(), epoch); ent != nil && !ent.confirmed && ent.gen >= gens[gi]-3 {
					s.touchLocked(elem)
					if ent.gen >= gens[gi]-1 {
						d.Class, d.Write = classifySeen(caller, []string{ent.value}, nil)
					} else {
						d.Class, d.Write = classifySeen(caller, nil, []string{ent.value})
					}
					continue
				}
			}
			d.Class, d.Write = classifySeen(caller, recent, older)
			if hit {
				// Warm the LRU with the generation the hit was committed in, never now.
				s.mergeLocked(d.Item.Key(), newestGen, newestVal, epoch, true)
			}
		}
	}
	return res
}

// CheckWithinRequest classifies items without a seen store: the first
// occurrence of each item is New and a repeat within items is a Duplicate.
// CommitItems carries committer.
func CheckWithinRequest(items []Item, committer string) SeenCheck {
	c := strings.TrimSpace(committer)
	if c == "" || strings.Contains(c, "|") {
		c = SeenAnyCommitter
	}
	res := SeenCheck{Decisions: make([]SeenDecision, len(items)), committer: c}
	seen := make(map[ItemKey]struct{}, len(items))
	for i, it := range items {
		canonical, validPID := canonicalProjectUUID(it.ProjectID)
		if !validPID {
			res.Decisions[i] = SeenDecision{Item: it, Class: SeenNew, Write: true}
			continue
		}
		it.ProjectID = canonical
		k := it.Key()
		if _, dup := seen[k]; dup {
			res.Decisions[i] = SeenDecision{Item: it, Class: SeenDuplicate}
			continue
		}
		seen[k] = struct{}{}
		res.Decisions[i] = SeenDecision{Item: it, Class: SeenNew, Write: true}
	}
	return res
}

// CommitChecked records the Write decisions of check as committed by stamp.
// Call it only after those items' trajectory_items insert has committed.
// Refresh decisions are stored with the "|r" mark.
func (s *SeenStore) CommitChecked(ctx context.Context, check SeenCheck, stamp SeenStamp) {
	if s == nil {
		return
	}
	committer := s.normalizeCommitter(stamp.Committer)
	cs := make([]seenCommit, 0, len(check.Decisions))
	for _, d := range check.Decisions {
		if d.Write {
			cs = append(cs, seenCommit{item: d.Item, committer: committer, refresh: d.Class == SeenRefresh, unbilled: stamp.Unbilled})
		}
	}
	s.commit(ctx, cs, stamp.At)
}

// Commit records items as committed by stamp (first committer wins), ignoring
// their Commit field. Use it for items that were not classified by Check.
func (s *SeenStore) Commit(ctx context.Context, items []Item, stamp SeenStamp) {
	if s == nil {
		return
	}
	committer := s.normalizeCommitter(stamp.Committer)
	cs := make([]seenCommit, len(items))
	for i, it := range items {
		cs[i] = seenCommit{item: it, committer: committer, unbilled: stamp.Unbilled}
	}
	s.commit(ctx, cs, stamp.At)
}

type seenCommit struct {
	item      Item
	committer string
	refresh   bool
	unbilled  bool
}

func (s *SeenStore) commit(ctx context.Context, cs []seenCommit, at time.Time) {
	if len(cs) == 0 {
		return
	}
	if at.IsZero() {
		at = s.now()
	}
	seenInCall := make(map[ItemKey]struct{}, len(cs))
	uniq := cs[:0:0]
	for _, c := range cs {
		if c.unbilled {
			// Never credited to a later request: record nothing.
			continue
		}
		canonical, validPID := canonicalProjectUUID(c.item.ProjectID)
		if !validPID {
			continue
		}
		c.item.ProjectID = canonical
		k := c.item.Key()
		if _, dup := seenInCall[k]; dup {
			continue
		}
		seenInCall[k] = struct{}{}
		uniq = append(uniq, c)
	}
	if len(uniq) == 0 {
		return
	}
	epoch, ok := s.epochState(ctx)
	if !ok {
		// Without the epoch nothing recorded now could be trusted later.
		return
	}
	values := make([]string, len(uniq))
	gens := make([]int64, len(uniq))
	for i, c := range uniq {
		values[i] = seenValue(c.committer, c.refresh)
		gens[i] = seenGen(at, s.genLen(c.item.ScopeID))
	}
	winners := append([]string(nil), values...)
	fromRedis := make([]bool, len(uniq))
	var fence map[string]uint64
	if s.rdb != nil {
		fence = make(map[string]uint64)
		s.mu.Lock()
		for _, c := range uniq {
			fence[c.item.ProjectID] = s.projFence[c.item.ProjectID]
		}
		s.mu.Unlock()
		if limit, ok := s.sharedWriteLimit(ctx); ok {
			s.writeShared(ctx, limit, epoch, uniq, gens, winners, fromRedis)
		}
	}

	s.mu.Lock()
	for i, c := range uniq {
		if fence != nil && s.projFence[c.item.ProjectID] != fence[c.item.ProjectID] {
			// Erased or forgotten while the shared write was in flight.
			continue
		}
		s.mergeLocked(c.item.Key(), gens[i], winners[i], epoch, fromRedis[i])
	}
	s.mu.Unlock()
}

// mergeLocked records a commit of k in generation gen. A newer generation
// replaces the entry; within the same generation the first committer wins
// unless the value is authoritative (it came from Redis).
func (s *SeenStore) mergeLocked(k ItemKey, gen int64, value, storeEpoch string, authoritative bool) {
	pe := s.projEpoch[k.ProjectID]
	if elem, ok := s.entries[k]; ok {
		ent := elem.Value.(*lruEntry)
		if ent.storeEpoch != storeEpoch || ent.projEpoch != pe {
			if ent.projEpoch != pe {
				s.projCount[k.ProjectID]++
			}
			ent.gen, ent.value, ent.storeEpoch, ent.projEpoch = gen, value, storeEpoch, pe
			s.setConfirmedLocked(elem, s.rdb == nil || authoritative)
			s.touchLocked(elem)
			return
		}
		switch {
		case gen > ent.gen:
			// A newer local-only commit is a fresh decision: it is confirmed
			// only if this commit was admitted (or the store is local-only).
			ent.gen, ent.value = gen, value
			s.setConfirmedLocked(elem, s.rdb == nil || authoritative)
		case gen == ent.gen && authoritative:
			ent.value = value
			s.setConfirmedLocked(elem, true)
		}
		s.touchLocked(elem)
		return
	}
	if s.ll.Len() >= s.cap {
		// Unconfirmed local fallbacks are evicted before confirmed entries, so
		// denied admissions cannot displace durable shared state indefinitely.
		// unconf holds exactly the unconfirmed entries in ll order, so its
		// back is the least recently used unconfirmed entry; without one the
		// victim is the back of ll. Either way one node is examined.
		var victim *list.Element
		if u := s.unconf.Back(); u != nil {
			s.evictVisits++
			victim = u.Value.(*list.Element)
		} else if b := s.ll.Back(); b != nil {
			s.evictVisits++
			victim = b
		}
		if victim != nil {
			s.removeLocked(victim)
		}
	}
	elem := s.ll.PushFront(&lruEntry{key: k, gen: gen, value: value, storeEpoch: storeEpoch, projEpoch: pe})
	s.entries[k] = elem
	s.setConfirmedLocked(elem, s.rdb == nil || authoritative)
	s.projCount[k.ProjectID]++
}

// setConfirmedLocked sets the confirmed flag of elem's entry and keeps
// s.unconf in step. An entry that becomes unconfirmed is linked at the front
// of s.unconf; every caller also moves it to the front of s.ll (touchLocked or
// PushFront), so both lists keep the same order.
func (s *SeenStore) setConfirmedLocked(elem *list.Element, confirmed bool) {
	ent := elem.Value.(*lruEntry)
	ent.confirmed = confirmed
	switch {
	case confirmed && ent.unconf != nil:
		s.unconf.Remove(ent.unconf)
		ent.unconf = nil
	case !confirmed && ent.unconf == nil:
		ent.unconf = s.unconf.PushFront(elem)
	}
}

// touchLocked marks elem as the most recently used entry, in s.ll and, for an
// unconfirmed entry, in s.unconf.
func (s *SeenStore) touchLocked(elem *list.Element) {
	s.ll.MoveToFront(elem)
	if u := elem.Value.(*lruEntry).unconf; u != nil {
		s.unconf.MoveToFront(u)
	}
}

func (s *SeenStore) removeLocked(elem *list.Element) {
	ent := elem.Value.(*lruEntry)
	s.ll.Remove(elem)
	if ent.unconf != nil {
		s.unconf.Remove(ent.unconf)
		ent.unconf = nil
	}
	delete(s.entries, ent.key)
	if ent.projEpoch == s.projEpoch[ent.key.ProjectID] {
		if n := s.projCount[ent.key.ProjectID] - 1; n > 0 {
			s.projCount[ent.key.ProjectID] = n
		} else {
			delete(s.projCount, ent.key.ProjectID)
		}
	}
}

func (s *SeenStore) redisWritable(ctx context.Context) bool {
	_, ok := s.sharedWriteLimit(ctx)
	return ok
}

func (s *SeenStore) logRateLimited(kind string, level slog.Level, msg string, args ...any) {
	if s.log == nil {
		return
	}
	now := time.Now()
	s.logMu.Lock()
	last, seen := s.lastLog[kind]
	if seen && now.Sub(last) < seenLogInterval {
		s.logMu.Unlock()
		return
	}
	s.lastLog[kind] = now
	s.logMu.Unlock()
	s.log.Log(context.Background(), level, msg, append(args, "event", msg)...)
}

// InvalidateProject drops every pod-local entry of projectID in O(1) by
// bumping the project's epoch; stale entries are replaced lazily. It returns
// how many entries were invalidated. Wired to Redis `fi:project:invalidate`.
// It does not touch Redis: while the project's Redis keys exist, a later
// check reads them again. Erasure must also remove those keys
// (EraseProjectSeenKeys).
func (s *SeenStore) InvalidateProject(projectID string) int {
	if s == nil {
		return 0
	}
	canonical, ok := canonicalProjectUUID(projectID)
	if !ok {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	n := s.projCount[canonical]
	delete(s.projCount, canonical)
	s.projEpoch[canonical]++
	s.projFence[canonical]++
	return n
}

// RedisErrors returns the cumulative number of Redis fail-open events.
func (s *SeenStore) RedisErrors() uint64 { return s.redisErr.Load() }

// Stats returns cumulative counters for health reporting. Run logs them.
func (s *SeenStore) Stats() SeenStats {
	return SeenStats{
		RedisOps:          s.redisOps.Load(),
		RedisErrors:       s.redisErr.Load(),
		BudgetSkips:       s.budgetSkips.Load(),
		InstanceMemStops:  s.memStops.Load(),
		MemProbeErrors:    s.probeErrs.Load(),
		EpochUnavailable:  s.epochUnav.Load(),
		InvalidCommitters: s.badCommit.Load(),
	}
}

// CheckNew is the original read-only check, kept for existing callers. It
// classifies with SeenAnyCommitter: newItems are the items to write (New and
// Refresh), as passed in, and everything else is reported as reused.
func (s *SeenStore) CheckNew(ctx context.Context, items []Item) (newItems []Item, reusedCount int, reusedBytes int64) {
	if len(items) == 0 {
		return nil, 0, 0
	}
	res := s.Check(ctx, items, SeenAnyCommitter)
	for _, d := range res.Decisions {
		if d.Write {
			newItems = append(newItems, d.Item)
			continue
		}
		reusedCount++
		reusedBytes += int64(len(d.Item.Content))
	}
	return newItems, reusedCount, reusedBytes
}

// MarkCommitted commits items stamped now, each as its Commit field says
// (zero Commit: a plain commit by SeenAnyCommitter). Call it only after the
// trajectory_items insert has committed. Prefer MarkCommittedAt with the
// persisted_at stamp of the insert.
func (s *SeenStore) MarkCommitted(ctx context.Context, items []Item) {
	s.MarkCommittedAt(ctx, items, time.Time{})
}

// MarkCommittedAt commits items as each one's Commit field says, in the
// generation of at, the persisted_at stamp the trajectory_items insert wrote
// (zero: now). Call it only after that insert has committed. Items that come
// from a Batch keep the Commit of their first occurrence.
func (s *SeenStore) MarkCommittedAt(ctx context.Context, items []Item, at time.Time) {
	if s == nil || len(items) == 0 {
		return
	}
	cs := make([]seenCommit, len(items))
	for i, it := range items {
		cs[i] = seenCommit{
			item:      it,
			committer: s.normalizeCommitter(it.Commit.Committer),
			refresh:   it.Commit.Refresh,
			unbilled:  it.Commit.Unbilled,
		}
	}
	s.commit(ctx, cs, at)
}

// FilterNew runs CheckNew followed by MarkCommitted for single-step callers
// and tests. Production pipelines check at convert time and commit only after
// ClickHouse commits `trajectory_items`.
func (s *SeenStore) FilterNew(ctx context.Context, items []Item) (newItems []Item, reusedCount int, reusedBytes int64) {
	newItems, reusedCount, reusedBytes = s.CheckNew(ctx, items)
	if len(newItems) > 0 {
		s.MarkCommitted(ctx, newItems)
	}
	return newItems, reusedCount, reusedBytes
}

// Forget removes items from the pod-local LRU and, best effort, from every
// generation still read in Redis, so that a failed trajectory_items write
// that fell back to inline makes later turns write the items again. Other
// pods' LRU entries are not reached: they keep reusing until their entry
// leaves the reuse window, an epoch change or an invalidation.
func (s *SeenStore) Forget(ctx context.Context, items []Item) {
	if s == nil || len(items) == 0 {
		return
	}
	s.mu.Lock()
	fenced := make(map[string]bool)
	for _, it := range items {
		if elem, ok := s.entries[it.Key()]; ok {
			s.removeLocked(elem)
		}
		if !fenced[it.ProjectID] {
			fenced[it.ProjectID] = true
			s.projFence[it.ProjectID]++
		}
	}
	s.mu.Unlock()

	if s.rdb == nil {
		return
	}
	// A Check that started after the removal above may read fields before the
	// HDEL below removes them and refill the LRU; once Redis has been updated,
	// remove the items again and fence reads still in flight.
	defer func() {
		s.mu.Lock()
		for _, it := range items {
			if elem, ok := s.entries[it.Key()]; ok {
				s.removeLocked(elem)
			}
		}
		for pid := range fenced {
			s.projFence[pid]++
		}
		s.mu.Unlock()
	}()
	epoch, ok := s.epochState(ctx)
	if !ok {
		return
	}
	now := s.now()
	type scopeKey struct{ projectID, scopeID string }
	groups := make(map[scopeKey][]string)
	order := make([]scopeKey, 0)
	for _, it := range items {
		canonical, validPID := canonicalProjectUUID(it.ProjectID)
		if !validPID {
			continue
		}
		sk := scopeKey{canonical, it.ScopeID}
		if _, ok := groups[sk]; !ok {
			order = append(order, sk)
		}
		groups[sk] = append(groups[sk], it.ItemHash)
	}
	rctx, cancel := context.WithTimeout(ctx, seenRedisTimeout)
	defer cancel()
	pipe := s.rdb.Pipeline()
	for _, sk := range order {
		g := seenGen(now, s.genLen(sk.scopeID))
		for back := int64(0); back < 4; back++ {
			pipe.HDel(rctx, seenKey(sk.projectID, epoch, sk.scopeID, g-back, s.genLen(sk.scopeID)), groups[sk]...)
		}
	}
	s.redisOps.Add(1)
	if _, err := pipe.Exec(rctx); err != nil {
		s.redisErr.Add(1)
		s.logRateLimited("forget", slog.LevelWarn, "trajectory_seen_redis_error", "op", "forget", "err", err.Error())
	}
}

// StartupCheck pings Redis and runs one HMGET against the v2 layout, logging
// a WARN when either fails. It never changes seen state. Run calls it.
func (s *SeenStore) StartupCheck(ctx context.Context) error {
	if s == nil || s.rdb == nil {
		return nil
	}
	rctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	err := s.rdb.Ping(rctx).Err()
	if err == nil {
		err = s.rdb.HMGet(rctx, seenKey(seenProbeProjectID, seenLocalEpoch, ProjectScopeID, 0, s.genLen(ProjectScopeID)), "probe").Err()
	}
	if err != nil {
		s.log.Warn("trajectory seen store Redis check failed; nothing is reused until Redis answers",
			"event", "trajectory_seen_redis_unavailable", "err", err.Error())
	}
	return err
}

// SeenProjectKeyPatterns returns the SCAN MATCH patterns covering every seen
// key of projectID: the v2 layout and the legacy traj:seen:<project>:<scope>
// SETs. Erasure must clear both.
func SeenProjectKeyPatterns(projectID string) ([]string, error) {
	if strings.TrimSpace(projectID) == "" {
		return nil, errors.New("trajectory: empty project id")
	}
	if projectID == "v2" || strings.Contains(projectID, ":") {
		// "v2" would make the legacy pattern match every project's v2 keys.
		return nil, fmt.Errorf("trajectory: invalid project id %q for seen-key erasure", projectID)
	}
	p := escapeRedisGlob(projectID)
	return []string{seenKeyPrefix + p + ":*", seenLegacyPrefix + p + ":*"}, nil
}

func escapeRedisGlob(s string) string {
	var b strings.Builder
	for _, r := range s {
		switch r {
		case '*', '?', '[', ']', '\\', '^':
			b.WriteByte('\\')
		}
		b.WriteRune(r)
	}
	return b.String()
}

// EraseProjectSeenKeys removes every seen key of projectID (v2 and legacy)
// with SCAN MATCH and UNLINK in batches, never KEYS. It returns the number of
// keys removed.
func EraseProjectSeenKeys(ctx context.Context, rdb *redis.Client, projectID string) (int, error) {
	patterns, err := SeenProjectKeyPatterns(projectID)
	if err != nil {
		return 0, err
	}
	if rdb == nil {
		return 0, nil
	}
	removed := 0
	for _, pat := range patterns {
		var cursor uint64
		for {
			keys, next, err := rdb.Scan(ctx, cursor, pat, seenScanCount).Result()
			if err != nil {
				return removed, err
			}
			if len(keys) > 0 {
				n, err := rdb.Unlink(ctx, keys...).Result()
				if err != nil {
					return removed, err
				}
				removed += int(n)
			}
			cursor = next
			if cursor == 0 {
				break
			}
		}
	}
	return removed, nil
}

// EraseProject invalidates the project's pod-local entries and removes its
// Redis seen keys.
func (s *SeenStore) EraseProject(ctx context.Context, projectID string) (int, error) {
	if s == nil {
		return 0, nil
	}
	if _, err := SeenProjectKeyPatterns(projectID); err != nil {
		return 0, err
	}
	s.InvalidateProject(projectID)
	n, err := EraseProjectSeenKeys(ctx, s.rdb, projectID)
	// A Check that started after the first invalidation may have read keys
	// before they were unlinked; invalidate again so it cannot refill.
	s.InvalidateProject(projectID)
	return n, err
}

// SeenContract is the value of one writer's field in SeenContractKey.
type SeenContract struct {
	Version int `json:"v"`
	// Writer is the collector that wrote this field (also the field name).
	Writer string `json:"writer"`
	// WrittenAt is when the field was last written (unix seconds).
	WrittenAt int64 `json:"written_at"`
	// MaxReuseAgeSeconds is the largest reuse age the writer's store enforces
	// on any scope (SeenStore.MaxReuseAge).
	MaxReuseAgeSeconds int64 `json:"max_reuse_age_s"`
	// KeyLifetimeSeconds is the longest a seen entry can stay readable after
	// its commit: 4 generations plus slack (2 * max_reuse_age + 1h).
	KeyLifetimeSeconds int64 `json:"key_lifetime_s"`
}

// SeenLocation is the value of one writer's field in SeenStoreLocationKey.
type SeenLocation struct {
	// Store is the SeenStoreIDKey value of the Redis the writer's store uses.
	Store string `json:"store"`
	// WrittenAt is when the field was last written (unix seconds).
	WrittenAt int64 `json:"written_at"`
}

// PublishLocationTo makes Run write this collector's SeenStoreLocationKey
// field on shared, the collector's own Redis (which holds the dedup gate
// key), whether or not the store has a Redis of its own. Call it before Run.
func (s *SeenStore) PublishLocationTo(shared *redis.Client) {
	if s != nil {
		s.location = shared
	}
}

// WriteLocation writes this collector's SeenStoreLocationKey field naming the
// store's SeenStoreIDKey (creating it once), with SeenStoreLastKey when the
// id was read, refreshes the key's TTL, and removes fields older than
// SeenContractTTL (collectors that stopped without removing theirs). When
// the id cannot be read the field still goes out, naming no store, which the
// backend refuses, and the read error is returned. It does nothing without
// both clients.
func (s *SeenStore) WriteLocation(ctx context.Context) error {
	if s == nil || s.rdb == nil || s.location == nil {
		return nil
	}
	rctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	id, storeErr := s.storeID(rctx)
	// The collector's Redis clock, which the backend reads too, so pod and
	// backend clock skew cannot make a field look fresh or stale.
	now, err := s.location.Time(rctx).Result()
	if err != nil {
		return err
	}
	body, err := json.Marshal(SeenLocation{Store: id, WrittenAt: now.Unix()})
	if err != nil {
		return err
	}
	pipe := s.location.TxPipeline()
	pipe.HSet(rctx, SeenStoreLocationKey, s.writerID, string(body))
	pipe.Expire(rctx, SeenStoreLocationKey, SeenContractTTL)
	if id != "" {
		pipe.Set(rctx, SeenStoreLastKey, id, 0)
	}
	all := pipe.HGetAll(rctx, SeenStoreLocationKey)
	if _, err := pipe.Exec(rctx); err != nil {
		return err
	}
	var stale []string
	for field, raw := range all.Val() {
		var l SeenLocation
		if json.Unmarshal([]byte(raw), &l) != nil || now.Sub(time.Unix(l.WrittenAt, 0)) > SeenContractTTL {
			stale = append(stale, field)
		}
	}
	if len(stale) > 0 {
		if err := s.location.HDel(rctx, SeenStoreLocationKey, stale...).Err(); err != nil {
			return err
		}
	}
	return storeErr
}

// storeID returns the store Redis's SeenStoreIDKey, creating it the first
// time, or "" with the error when it cannot be read. It reads before it
// writes, so a store at its memory limit (noeviction) still names its id.
func (s *SeenStore) storeID(ctx context.Context) (string, error) {
	id, err := s.rdb.Get(ctx, SeenStoreIDKey).Result()
	if err == nil {
		return nonEmptyStoreID(id)
	}
	if !errors.Is(err, redis.Nil) {
		return "", err
	}
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	if err := s.rdb.SetNX(ctx, SeenStoreIDKey, hex.EncodeToString(b[:]), 0).Err(); err != nil {
		return "", err
	}
	if id, err = s.rdb.Get(ctx, SeenStoreIDKey).Result(); err != nil {
		return "", err
	}
	return nonEmptyStoreID(id)
}

// nonEmptyStoreID refuses an empty SeenStoreIDKey (only a hand-written SET
// leaves one): it names no store, and SET NX would never replace it, so it is
// returned as an error on every write until someone removes it.
func nonEmptyStoreID(id string) (string, error) {
	if id == "" {
		return "", errors.New("trajectory: the seen store's id (" + SeenStoreIDKey + ") is empty; delete it so a collector writes a new one")
	}
	return id, nil
}

// WriteContract writes this collector's field of SeenContractKey with the
// store's own reuse age, refreshes the key's TTL, and removes fields whose
// written_at is older than SeenContractTTL (collectors that stopped without
// removing theirs).
func (s *SeenStore) WriteContract(ctx context.Context) error {
	if s == nil || s.rdb == nil {
		return errors.New("trajectory: no Redis client for the seen contract key")
	}
	age := s.MaxReuseAge()
	now := s.now()
	body, err := json.Marshal(SeenContract{
		Version:            seenContractVer,
		Writer:             s.writerID,
		WrittenAt:          now.Unix(),
		MaxReuseAgeSeconds: int64(age / time.Second),
		KeyLifetimeSeconds: int64((2*age + seenKeySlack) / time.Second),
	})
	if err != nil {
		return err
	}
	rctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	pipe := s.rdb.TxPipeline()
	pipe.HSet(rctx, SeenContractKey, s.writerID, string(body))
	pipe.Expire(rctx, SeenContractKey, SeenContractTTL)
	all := pipe.HGetAll(rctx, SeenContractKey)
	if _, err := pipe.Exec(rctx); err != nil {
		return err
	}
	var stale []string
	for field, raw := range all.Val() {
		var c SeenContract
		if json.Unmarshal([]byte(raw), &c) != nil || now.Sub(time.Unix(c.WrittenAt, 0)) > SeenContractTTL {
			stale = append(stale, field)
		}
	}
	if len(stale) > 0 {
		return s.rdb.HDel(rctx, SeenContractKey, stale...).Err()
	}
	return nil
}

// Run does the store's background work until ctx ends: a startup Redis check
// (a WARN when it fails), this collector's SeenContractKey field written at
// once and every SeenContractRefresh (with Stats logged), and the field
// removed on shutdown. With PublishLocationTo it also writes this collector's
// SeenStoreLocationKey field at once and every SeenLocationRefresh, and
// removes it on shutdown. It returns at once for an LRU-only store. The
// server starts it only when the trajectory store is active.
func (s *SeenStore) Run(ctx context.Context) {
	s.run(ctx, SeenContractRefresh)
}

func (s *SeenStore) run(ctx context.Context, interval time.Duration) {
	if s == nil || s.rdb == nil {
		return
	}
	_ = s.StartupCheck(ctx)
	write := func() {
		s.redisOps.Add(1)
		if err := s.WriteContract(ctx); err != nil && ctx.Err() == nil {
			s.redisErr.Add(1)
			s.logRateLimited("contract", slog.LevelWarn, "trajectory_seen_redis_error", "op", "contract", "err", err.Error())
		}
	}
	// The location write touches the collector's Redis too, so its failures
	// are logged, not counted as seen-store Redis errors.
	locate := func() {
		if err := s.WriteLocation(ctx); err != nil && ctx.Err() == nil {
			s.logRateLimited("location", slog.LevelWarn, "trajectory_seen_redis_error", "op", "location", "err", err.Error())
		}
	}
	write()
	locate()
	t := time.NewTicker(interval)
	defer t.Stop()
	lt := time.NewTicker(SeenLocationRefresh)
	defer lt.Stop()
	for {
		select {
		case <-ctx.Done():
			dctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Second)
			_ = s.rdb.HDel(dctx, SeenContractKey, s.writerID).Err()
			if s.location != nil {
				_ = s.location.HDel(dctx, SeenStoreLocationKey, s.writerID).Err()
			}
			cancel()
			return
		case <-lt.C:
			locate()
		case <-t.C:
			write()
			st := s.Stats()
			s.log.Info("trajectory seen store stats", "event", "trajectory_seen_stats",
				"redis_errors", st.RedisErrors, "budget_skips", st.BudgetSkips,
				"instance_mem_stops", st.InstanceMemStops,
				"mem_probe_errors", st.MemProbeErrors, "epoch_unavailable", st.EpochUnavailable,
				"invalid_committers", st.InvalidCommitters)
		}
	}
}
