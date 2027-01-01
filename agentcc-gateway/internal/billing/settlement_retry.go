package billing

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// SettlementReplayer settles one managed-credit hold against the ledger.
// Ledger implementations are idempotent per holdID for SettledMarkerTTL.
type SettlementReplayer interface {
	Settle(ctx context.Context, orgID, holdID string, rec Settlement) (SettleResult, error)
}

// PendingSettlementStore persists failed settlements so they survive transient
// ledger outages and gateway restarts until replay succeeds or expires.
type PendingSettlementStore interface {
	Save(ctx context.Context, key string, payload []byte) error
	LoadAll(ctx context.Context) (map[string][]byte, error)
	Delete(ctx context.Context, key string) error
}

const (
	defaultSettlementRetryInterval    = 2 * time.Second
	defaultSettlementRetryBackoffBase = 2 * time.Second
	defaultSettlementRetryBackoffMax  = 2 * time.Minute
	defaultSettlementRetryOpTimeout   = 5 * time.Second
	// SettlementRetryMaxAge is how long a failed settlement is sent again.
	// Strictly below SettledMarkerTTL (7d) so an ambiguous settle can never
	// replay after the ledger's idempotency marker expires.
	SettlementRetryMaxAge          = 24 * time.Hour
	settlementMarkerAgeGuard       = 24 * time.Hour
	defaultSettlementRetryMaxQueue = 10_000
)

// SettlementRetryOptions configures a SettlementRetryQueue.
type SettlementRetryOptions struct {
	Component    string
	Store        PendingSettlementStore
	TickInterval time.Duration
	BackoffBase  time.Duration
	BackoffMax   time.Duration
	MaxAttempts  int
	MaxAge       time.Duration
	MaxQueue     int
	OpTimeout    time.Duration
	Now          func() time.Time
}

type pendingSettlementItem struct {
	key         string
	orgID       string
	holdID      string
	rec         Settlement
	attempts    int
	firstSeenAt time.Time
	nextRetryAt time.Time
	lastError   string
}

type durablePendingSettlement struct {
	OrgID         string     `json:"org_id"`
	HoldID        string     `json:"hold_id"`
	Rec           Settlement `json:"rec"`
	Attempts      int        `json:"attempts,omitempty"`
	FirstSeenAtMs int64      `json:"first_seen_at_ms,omitempty"`
	NextRetryAtMs int64      `json:"next_retry_at_ms,omitempty"`
	LastError     string     `json:"last_error,omitempty"`
}

// SettlementRetryQueue retains failed managed-credit settlements, optionally
// backs them with a durable PendingSettlementStore, and replays them with
// exponential backoff until Ledger.Settle acknowledges them or the safety age
// window expires.
type SettlementRetryQueue struct {
	replayer     SettlementReplayer
	component    string
	tickInterval time.Duration
	backoffBase  time.Duration
	backoffMax   time.Duration
	maxAttempts  int
	maxAge       time.Duration
	maxQueue     int
	opTimeout    time.Duration
	nowFn        func() time.Time

	replayMu sync.Mutex

	mu      sync.Mutex
	store   PendingSettlementStore
	pending map[string]pendingSettlementItem
	running bool
	stopCh  chan struct{}
	doneCh  chan struct{}
	wakeCh  chan struct{}
}

// NewSettlementRetryQueue constructs a retry queue over replayer.
func NewSettlementRetryQueue(replayer SettlementReplayer, opts SettlementRetryOptions) *SettlementRetryQueue {
	component := strings.TrimSpace(opts.Component)
	if component == "" {
		component = "managed_credits"
	}
	tick := opts.TickInterval
	if tick <= 0 {
		tick = defaultSettlementRetryInterval
	}
	base := opts.BackoffBase
	if base <= 0 {
		base = defaultSettlementRetryBackoffBase
	}
	maxBackoff := opts.BackoffMax
	if maxBackoff <= 0 {
		maxBackoff = defaultSettlementRetryBackoffMax
	}
	if maxBackoff < base {
		maxBackoff = base
	}
	maxAgeLimit := SettledMarkerTTL - settlementMarkerAgeGuard
	maxAge := opts.MaxAge
	if maxAge <= 0 {
		maxAge = SettlementRetryMaxAge
	}
	if maxAge > maxAgeLimit {
		maxAge = maxAgeLimit
	}
	maxQueue := opts.MaxQueue
	if maxQueue <= 0 {
		maxQueue = defaultSettlementRetryMaxQueue
	}
	opTimeout := opts.OpTimeout
	if opTimeout <= 0 {
		opTimeout = defaultSettlementRetryOpTimeout
	}
	nowFn := opts.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	return &SettlementRetryQueue{
		replayer:     replayer,
		component:    component,
		tickInterval: tick,
		backoffBase:  base,
		backoffMax:   maxBackoff,
		maxAttempts:  opts.MaxAttempts,
		maxAge:       maxAge,
		maxQueue:     maxQueue,
		opTimeout:    opTimeout,
		nowFn:        nowFn,
		store:        opts.Store,
		pending:      make(map[string]pendingSettlementItem),
		wakeCh:       make(chan struct{}, 1),
	}
}

func pendingSettlementKey(orgID, holdID string) string {
	return orgID + "\x00" + holdID
}

func (q *SettlementRetryQueue) now() time.Time {
	if q != nil && q.nowFn != nil {
		return q.nowFn()
	}
	return time.Now()
}

func (q *SettlementRetryQueue) backoffForAttempt(attempt int) time.Duration {
	if attempt <= 0 {
		return q.backoffBase
	}
	d := q.backoffBase
	for i := 1; i < attempt; i++ {
		if d >= q.backoffMax/2 {
			return q.backoffMax
		}
		d *= 2
	}
	if d > q.backoffMax {
		return q.backoffMax
	}
	return d
}

// SetStore attaches or replaces the durable store backing queued settlements.
func (q *SettlementRetryQueue) SetStore(store PendingSettlementStore) {
	if q == nil {
		return
	}
	q.mu.Lock()
	q.store = store
	q.mu.Unlock()
}

func (q *SettlementRetryQueue) currentStore() PendingSettlementStore {
	if q == nil {
		return nil
	}
	q.mu.Lock()
	s := q.store
	q.mu.Unlock()
	return s
}

func marshalPendingSettlement(item pendingSettlementItem) ([]byte, error) {
	var firstMs, nextMs int64
	if !item.firstSeenAt.IsZero() {
		firstMs = item.firstSeenAt.UnixMilli()
	}
	if !item.nextRetryAt.IsZero() {
		nextMs = item.nextRetryAt.UnixMilli()
	}
	return json.Marshal(durablePendingSettlement{
		OrgID:         item.orgID,
		HoldID:        item.holdID,
		Rec:           item.rec,
		Attempts:      item.attempts,
		FirstSeenAtMs: firstMs,
		NextRetryAtMs: nextMs,
		LastError:     item.lastError,
	})
}

func unmarshalPendingSettlement(key string, raw []byte, fallbackNow time.Time) (pendingSettlementItem, error) {
	var d durablePendingSettlement
	if err := json.Unmarshal(raw, &d); err != nil {
		return pendingSettlementItem{}, err
	}
	if d.OrgID == "" || d.HoldID == "" {
		return pendingSettlementItem{}, fmt.Errorf("missing org_id or hold_id")
	}
	firstSeen := fallbackNow
	if d.FirstSeenAtMs > 0 {
		firstSeen = time.UnixMilli(d.FirstSeenAtMs)
	}
	var nextRetry time.Time
	if d.NextRetryAtMs > 0 {
		nextRetry = time.UnixMilli(d.NextRetryAtMs)
	}
	canonicalKey := pendingSettlementKey(d.OrgID, d.HoldID)
	if key == "" {
		key = canonicalKey
	}
	return pendingSettlementItem{
		key:         key,
		orgID:       d.OrgID,
		holdID:      d.HoldID,
		rec:         d.Rec,
		attempts:    d.Attempts,
		firstSeenAt: firstSeen,
		nextRetryAt: nextRetry,
		lastError:   d.LastError,
	}, nil
}

// Enqueue records a failed settlement for durable persistence and replay.
func (q *SettlementRetryQueue) Enqueue(orgID, holdID string, rec Settlement, lastErr error) {
	if q == nil || orgID == "" || holdID == "" {
		return
	}
	now := q.now()
	key := pendingSettlementKey(orgID, holdID)
	errMsg := ""
	if lastErr != nil {
		errMsg = lastErr.Error()
	}

	q.mu.Lock()
	existing, exists := q.pending[key]
	if !exists && len(q.pending) >= q.maxQueue {
		q.mu.Unlock()
		slog.Error(q.component+": pending settlement retry queue full; dropping failed settlement",
			"org_id", orgID, "hold_id", holdID, "kind", rec.Kind, "billed_micros", rec.BilledMicros, "max_queue", q.maxQueue)
		return
	}
	firstSeen := now
	attempts := 0
	if exists && !existing.firstSeenAt.IsZero() {
		firstSeen = existing.firstSeenAt
		attempts = existing.attempts
	}
	item := pendingSettlementItem{
		key:         key,
		orgID:       orgID,
		holdID:      holdID,
		rec:         rec,
		attempts:    attempts,
		firstSeenAt: firstSeen,
		nextRetryAt: now.Add(q.backoffBase),
		lastError:   errMsg,
	}
	q.pending[key] = item
	store := q.store
	q.mu.Unlock()

	if store != nil {
		if raw, err := marshalPendingSettlement(item); err == nil {
			opCtx, cancel := context.WithTimeout(context.Background(), q.opTimeout)
			if saveErr := store.Save(opCtx, key, raw); saveErr != nil {
				slog.Warn(q.component+": failed to persist pending settlement to durable store; keeping in memory",
					"org_id", orgID, "hold_id", holdID, "error", saveErr)
			}
			cancel()
		}
	}

	select {
	case q.wakeCh <- struct{}{}:
	default:
	}
}

// Load hydrates queued settlements from the configured PendingSettlementStore.
func (q *SettlementRetryQueue) Load(ctx context.Context) error {
	store := q.currentStore()
	if q == nil || store == nil {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	opCtx, cancel := context.WithTimeout(ctx, q.opTimeout)
	defer cancel()
	entries, err := store.LoadAll(opCtx)
	if err != nil {
		return err
	}
	now := q.now()
	var corruptKeys []string
	var loaded []pendingSettlementItem
	for key, raw := range entries {
		item, err := unmarshalPendingSettlement(key, raw, now)
		if err != nil {
			slog.Warn(q.component+": dropping corrupt pending settlement entry from durable store",
				"key", key, "error", err)
			corruptKeys = append(corruptKeys, key)
			continue
		}
		loaded = append(loaded, item)
	}
	for _, key := range corruptKeys {
		delCtx, delCancel := context.WithTimeout(context.WithoutCancel(ctx), q.opTimeout)
		_ = store.Delete(delCtx, key)
		delCancel()
	}
	if len(loaded) == 0 {
		return nil
	}
	q.mu.Lock()
	for _, item := range loaded {
		if _, exists := q.pending[item.key]; !exists {
			if len(q.pending) >= q.maxQueue {
				slog.Error(q.component+": pending settlement retry queue full during load",
					"org_id", item.orgID, "hold_id", item.holdID, "max_queue", q.maxQueue)
				break
			}
			q.pending[item.key] = item
		}
	}
	q.mu.Unlock()
	return nil
}

// Start loads any persisted pending settlements and starts the background
// replay loop until ctx is cancelled or Stop is called.
func (q *SettlementRetryQueue) Start(ctx context.Context) {
	if q == nil {
		return
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if err := q.Load(ctx); err != nil {
		slog.Warn(q.component+": failed to load durable pending settlements on startup", "error", err)
	}

	q.mu.Lock()
	if q.running {
		q.mu.Unlock()
		return
	}
	stopCh := make(chan struct{})
	doneCh := make(chan struct{})
	q.running = true
	q.stopCh = stopCh
	q.doneCh = doneCh
	q.mu.Unlock()

	go q.runLoop(ctx, stopCh, doneCh)
}

// Stop stops the background replay loop if running and waits for it to exit.
func (q *SettlementRetryQueue) Stop() {
	if q == nil {
		return
	}
	q.mu.Lock()
	if !q.running {
		q.mu.Unlock()
		return
	}
	stopCh := q.stopCh
	doneCh := q.doneCh
	q.running = false
	q.stopCh = nil
	q.doneCh = nil
	q.mu.Unlock()

	close(stopCh)
	<-doneCh
}

func (q *SettlementRetryQueue) runLoop(ctx context.Context, stopCh, doneCh chan struct{}) {
	defer func() {
		q.mu.Lock()
		if q.doneCh == doneCh {
			q.running = false
			q.stopCh = nil
			q.doneCh = nil
		}
		q.mu.Unlock()
		close(doneCh)
	}()

	if q.PendingCount() > 0 {
		q.Flush(ctx)
	}

	timer := time.NewTimer(q.nextWait())
	defer timer.Stop()

	resetTimer := func(d time.Duration) {
		if !timer.Stop() {
			select {
			case <-timer.C:
			default:
			}
		}
		timer.Reset(d)
	}

	for {
		select {
		case <-ctx.Done():
			return
		case <-stopCh:
			return
		case <-q.wakeCh:
			q.ReplayPending(ctx)
			resetTimer(q.nextWait())
		case <-timer.C:
			q.ReplayPending(ctx)
			resetTimer(q.nextWait())
		}
	}
}

func (q *SettlementRetryQueue) nextWait() time.Duration {
	now := q.now()
	wait := q.tickInterval

	q.mu.Lock()
	for _, item := range q.pending {
		if item.nextRetryAt.IsZero() || !now.Before(item.nextRetryAt) {
			wait = time.Millisecond
			break
		}
		if d := item.nextRetryAt.Sub(now); d < wait {
			wait = d
		}
	}
	q.mu.Unlock()

	if wait < time.Millisecond {
		wait = time.Millisecond
	}
	return wait
}

// PendingCount reports the number of queued failed settlements awaiting replay.
func (q *SettlementRetryQueue) PendingCount() int {
	if q == nil {
		return 0
	}
	q.mu.Lock()
	n := len(q.pending)
	q.mu.Unlock()
	return n
}

// ReplayPending replays all queued settlements whose backoff window is due.
// It returns the number of settlements still pending.
func (q *SettlementRetryQueue) ReplayPending(ctx context.Context) int {
	return q.replay(ctx, false)
}

// Flush immediately attempts to replay every queued settlement regardless of
// backoff timing (for graceful shutdown drains and tests). It returns the
// number of settlements still pending.
func (q *SettlementRetryQueue) Flush(ctx context.Context) int {
	return q.replay(ctx, true)
}

func (q *SettlementRetryQueue) replay(ctx context.Context, force bool) int {
	if q == nil || q.replayer == nil {
		return 0
	}
	if ctx == nil {
		ctx = context.Background()
	}

	q.replayMu.Lock()
	defer q.replayMu.Unlock()

	q.mu.Lock()
	if len(q.pending) == 0 {
		q.mu.Unlock()
		return 0
	}
	items := make([]pendingSettlementItem, 0, len(q.pending))
	for _, item := range q.pending {
		items = append(items, item)
	}
	store := q.store
	q.mu.Unlock()

	sort.Slice(items, func(i, j int) bool {
		if !items[i].firstSeenAt.Equal(items[j].firstSeenAt) {
			return items[i].firstSeenAt.Before(items[j].firstSeenAt)
		}
		return items[i].key < items[j].key
	})

	for _, item := range items {
		if ctx.Err() != nil {
			break
		}
		now := q.now()
		if reason := q.expiredReason(item, now); reason != "" {
			q.dropItem(ctx, store, item, reason)
			continue
		}
		if !force && !item.nextRetryAt.IsZero() && now.Before(item.nextRetryAt) {
			continue
		}

		opCtx, cancel := context.WithTimeout(ctx, q.opTimeout)
		res, err := q.replayer.Settle(opCtx, item.orgID, item.holdID, item.rec)
		cancel()

		if err == nil {
			if res.Clamped {
				slog.Error(q.component+": replayed settlement was cut to the account's remaining credit; the platform absorbs the rest",
					"hold_id", item.holdID, "org_id", item.orgID, "platform_loss_micros", res.PlatformLossMicros)
			}
			q.mu.Lock()
			delete(q.pending, item.key)
			q.mu.Unlock()
			if store != nil {
				delCtx, delCancel := context.WithTimeout(context.WithoutCancel(ctx), q.opTimeout)
				if delErr := store.Delete(delCtx, item.key); delErr != nil {
					slog.Warn(q.component+": failed to delete replayed settlement from durable store",
						"org_id", item.orgID, "hold_id", item.holdID, "error", delErr)
				}
				delCancel()
			}
			continue
		}

		item.attempts++
		item.lastError = err.Error()
		retryNow := q.now()
		if reason := q.expiredReason(item, retryNow); reason != "" {
			q.dropItem(ctx, store, item, reason)
			continue
		}
		item.nextRetryAt = retryNow.Add(q.backoffForAttempt(item.attempts))

		q.mu.Lock()
		if _, stillPresent := q.pending[item.key]; stillPresent {
			q.pending[item.key] = item
		}
		q.mu.Unlock()

		if store != nil {
			if raw, mErr := marshalPendingSettlement(item); mErr == nil {
				saveCtx, saveCancel := context.WithTimeout(context.WithoutCancel(ctx), q.opTimeout)
				if saveErr := store.Save(saveCtx, item.key, raw); saveErr != nil {
					slog.Warn(q.component+": failed to update pending settlement in durable store",
						"org_id", item.orgID, "hold_id", item.holdID, "error", saveErr)
				}
				saveCancel()
			}
		}
	}

	return q.PendingCount()
}

func (q *SettlementRetryQueue) expiredReason(item pendingSettlementItem, now time.Time) string {
	if !item.firstSeenAt.IsZero() && now.Sub(item.firstSeenAt) >= q.maxAge {
		return "max_age_exceeded"
	}
	if q.maxAttempts > 0 && item.attempts >= q.maxAttempts {
		return "max_attempts_exceeded"
	}
	return ""
}

func (q *SettlementRetryQueue) dropItem(ctx context.Context, store PendingSettlementStore, item pendingSettlementItem, reason string) {
	slog.Error(q.component+": dropping expired pending settlement after replay bounds exceeded",
		"org_id", item.orgID, "hold_id", item.holdID, "kind", item.rec.Kind, "billed_micros", item.rec.BilledMicros,
		"attempts", item.attempts, "reason", reason, "last_error", item.lastError)
	q.mu.Lock()
	delete(q.pending, item.key)
	q.mu.Unlock()
	if store != nil {
		delCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), q.opTimeout)
		_ = store.Delete(delCtx, item.key)
		cancel()
	}
}

// FileSettlementSpool is a durable local-disk PendingSettlementStore that
// stores each pending settlement as an atomically renamed 0600 JSON file so
// failed settlements survive both ledger outages and process restarts.
type FileSettlementSpool struct {
	dir string
	mu  sync.Mutex
}

type fileSpoolEnvelope struct {
	Key     string          `json:"key"`
	Payload json.RawMessage `json:"payload"`
}

// NewFileSettlementSpool creates (if needed) and returns a file-backed spool
// under dir. It verifies dir is writable so read-only mounts and unprivileged
// container filesystems fail fast at startup rather than on the first failed
// settlement.
func NewFileSettlementSpool(dir string) (*FileSettlementSpool, error) {
	dir = strings.TrimSpace(dir)
	if dir == "" {
		return nil, fmt.Errorf("settlement spool dir is empty")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("create settlement spool dir: %w", err)
	}
	probe, err := os.CreateTemp(dir, ".settle-probe-*.tmp")
	if err != nil {
		return nil, fmt.Errorf("settlement spool dir not writable: %w", err)
	}
	probePath := probe.Name()
	closeErr := probe.Close()
	removeErr := os.Remove(probePath)
	if closeErr != nil {
		return nil, fmt.Errorf("close settlement spool write probe: %w", closeErr)
	}
	if removeErr != nil {
		return nil, fmt.Errorf("remove settlement spool write probe: %w", removeErr)
	}
	return &FileSettlementSpool{dir: dir}, nil
}

// Dir returns the directory backing this settlement spool.
func (s *FileSettlementSpool) Dir() string {
	if s == nil {
		return ""
	}
	return s.dir
}

func (s *FileSettlementSpool) pathFor(key string) string {
	sum := sha256.Sum256([]byte(key))
	return filepath.Join(s.dir, hex.EncodeToString(sum[:])+".json")
}

// Save atomically persists payload under key.
func (s *FileSettlementSpool) Save(ctx context.Context, key string, payload []byte) error {
	if s == nil {
		return nil
	}
	if ctx != nil && ctx.Err() != nil {
		return ctx.Err()
	}
	raw, err := json.Marshal(fileSpoolEnvelope{
		Key:     key,
		Payload: append(json.RawMessage(nil), payload...),
	})
	if err != nil {
		return err
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	tmp, err := os.CreateTemp(s.dir, ".settle-*.tmp")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()

	if _, err := tmp.Write(raw); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, s.pathFor(key)); err != nil {
		return err
	}
	cleanup = false
	return nil
}

// LoadAll reads every persisted settlement file from the spool directory.
func (s *FileSettlementSpool) LoadAll(ctx context.Context) (map[string][]byte, error) {
	if s == nil {
		return nil, nil
	}
	if ctx != nil && ctx.Err() != nil {
		return nil, ctx.Err()
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	entries, err := os.ReadDir(s.dir)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	out := make(map[string][]byte, len(entries))
	for _, entry := range entries {
		if entry.IsDir() || strings.HasPrefix(entry.Name(), ".") || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		fullPath := filepath.Join(s.dir, entry.Name())
		raw, err := os.ReadFile(fullPath)
		if err != nil {
			slog.Warn("settlement spool: unable to read file; skipping", "file", entry.Name(), "error", err)
			continue
		}
		var env fileSpoolEnvelope
		if err := json.Unmarshal(raw, &env); err != nil || env.Key == "" || len(env.Payload) == 0 {
			slog.Warn("settlement spool: removing corrupt file", "file", entry.Name(), "error", err)
			_ = os.Remove(fullPath)
			continue
		}
		out[env.Key] = []byte(env.Payload)
	}
	return out, nil
}

// Delete removes the persisted settlement file for key if present.
func (s *FileSettlementSpool) Delete(ctx context.Context, key string) error {
	if s == nil {
		return nil
	}
	if ctx != nil && ctx.Err() != nil {
		return ctx.Err()
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	err := os.Remove(s.pathFor(key))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}
