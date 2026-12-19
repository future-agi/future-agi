package trajectory

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	seenBudgetKey           = "traj:budget:reservations:1"
	seenBudgetWitness       = "traj:budget:initialized:1"
	seenBudgetChunk         = 64
	maxReservation    int64 = 1 << 52
)

// seenCommitConflictAttempts bounds how many times in all a chunk is run
// when a concurrent write to its keys aborts the commit EXEC.
const seenCommitConflictAttempts = 3

// seenLedgerAttempts bounds how many times in all one chunk's reservation is
// charged when concurrent charges keep changing the ledger.
const seenLedgerAttempts = 3

var errLedger = errors.New("incomplete seen-store reservation ledger")

// errLedgerContended reports a ledger that stayed contended through every
// reservation attempt. It is not redis.TxFailedErr, so the chunk is not run
// again on top of those attempts.
var errLedgerContended = errors.New("seen-store reservation ledger stayed contended")

type budgetField struct {
	key, field, value, prior string
	expiry                   time.Time
	existed, admitted        bool
}

// The encoded ledger contains at most six short expiry-day counters, no tenant
// or item identifiers. GETRANGE limits reply size even for malformed state.
func parseLedger(raw, witness string, ttl, witnessTTL time.Duration, now int64) (map[int64]int64, int64, error) {
	days := map[int64]int64{}
	if raw == "1;" && witness == "0" && ttl == -1 && witnessTTL == -1 {
		return days, 0, nil
	}
	if ttl != -1 || witnessTTL != -1 || len(raw) > 256 || !strings.HasPrefix(raw, "1;") {
		return nil, 0, errLedger
	}
	parts := strings.Split(raw[2:], ";")
	if len(parts) > 6 {
		return nil, 0, errLedger
	}
	var total, live int64
	for _, part := range parts {
		k, v, ok := strings.Cut(part, ":")
		d, e := strconv.ParseInt(k, 10, 64)
		n, e2 := strconv.ParseInt(v, 10, 64)
		if !ok || e != nil || e2 != nil || d <= 0 || n <= 0 || n > maxReservation-total {
			return nil, 0, errLedger
		}
		if _, duplicate := days[d]; duplicate {
			return nil, 0, errLedger
		}
		days[d] = n
		total += n
	}
	expected, e := strconv.ParseInt(witness, 10, 64)
	if e != nil || expected != total {
		return nil, 0, errLedger
	}
	for d, n := range days {
		if d <= now/86400 {
			delete(days, d)
		} else {
			live += n
		}
	}
	return days, live, nil
}
func encodeLedger(days map[int64]int64) string {
	var parts []string
	for d, n := range days {
		parts = append(parts, fmt.Sprintf("%d:%d", d, n))
	}
	sort.Strings(parts)
	return "1;" + strings.Join(parts, ";")
}

// Reserve BEFORE touching data: even a dropped connection or partial EXEC
// cannot publish an uncharged field. WATCH serializes collectors; uncertainty
// and contention can waste (time-bounded) reservations, never mint headroom.
func (s *SeenStore) reserve(ctx context.Context, limit int64, fs []budgetField) error {
	return s.rdb.Watch(ctx, func(tx *redis.Tx) error {
		p := tx.Pipeline()
		raw := p.GetRange(ctx, seenBudgetKey, 0, 256)
		wit := p.GetRange(ctx, seenBudgetWitness, 0, 32)
		ttl := p.TTL(ctx, seenBudgetKey)
		wt := p.TTL(ctx, seenBudgetWitness)
		clock := p.Time(ctx)
		em := p.MemoryUsage(ctx, SeenEpochKey)
		wc := p.HLen(ctx, SeenContractKey)
		if _, err := p.Exec(ctx); err != nil {
			return err
		}
		now := clock.Val().Unix()
		days, live, err := parseLedger(raw.Val(), wit.Val(), ttl.Val(), wt.Val(), now)
		if err != nil {
			return err
		}
		if wc.Val() > 256 {
			return errors.New("seen contract exceeds bounded measurement")
		}
		var ctl int64
		if wc.Val() > 0 {
			var m *redis.IntCmd
			if wc.Val() <= 5 {
				m = tx.MemoryUsage(ctx, SeenContractKey)
			} else {
				m = tx.MemoryUsage(ctx, SeenContractKey, 256)
			}
			ctl, err = m.Result()
			if err != nil {
				return err
			}
		}
		if em.Val() <= 0 || ctl < 0 || em.Val() > maxReservation || ctl > maxReservation {
			return errLedger
		}
		total := live + 2048 + em.Val() + ctl
		if limit <= 0 || limit > maxReservation {
			limit = maxReservation
		}
		created := map[string]bool{}
		var add int64
		for i := range fs {
			f := &fs[i]
			f.admitted = false
			exp := f.expiry.Unix()
			if f.prior != "" || exp <= now || exp > now+97*3600 {
				continue
			}
			cost := int64(256) + 2*(int64(len(f.field))+int64(len(f.value)))
			if !f.existed && !created[f.key] {
				cost += 512 + 2*int64(len(f.key))
			}
			d := (exp + 86399) / 86400
			if cost > limit-total-add || (days[d] == 0 && len(days) >= 6) {
				continue
			}
			created[f.key] = true
			days[d] += cost
			add += cost
			f.admitted = true
		}
		if add == 0 {
			return nil
		}
		_, err = tx.TxPipelined(ctx, func(p redis.Pipeliner) error {
			p.Set(ctx, seenBudgetKey, encodeLedger(days), 0)
			p.Set(ctx, seenBudgetWitness, live+add, 0)
			return nil
		})
		return err
	}, seenBudgetKey, seenBudgetWitness, SeenEpochKey, SeenContractKey)
}

// Snapshot a bounded group of fields under WATCH. A competing write/erase
// between reservation and mutation makes EXEC fail with redis.TxFailedErr:
// nothing in it ran, so the caller may run the chunk again, which re-reads
// every field. A ledger that stays contended returns errLedgerContended
// instead, so its attempts are not repeated. Never replay an ambiguous data
// EXEC (a transport failure). All field writes precede all expirations in
// the same transaction.
func (s *SeenStore) writeChunk(ctx context.Context, limit int64, fs []budgetField) error {
	keys := make([]string, 0, len(fs))
	seen := map[string]bool{}
	for _, f := range fs {
		if !seen[f.key] {
			seen[f.key] = true
			keys = append(keys, f.key)
		}
	}
	return s.rdb.Watch(ctx, func(tx *redis.Tx) error {
		p := tx.Pipeline()
		exists := map[string]*redis.IntCmd{}
		for _, k := range keys {
			exists[k] = p.Exists(ctx, k)
		}
		prev := make([]*redis.StringCmd, len(fs))
		for i, f := range fs {
			prev[i] = p.HGet(ctx, f.key, f.field)
		}
		if _, err := p.Exec(ctx); err != nil && !errors.Is(err, redis.Nil) {
			return err
		}
		for i := range fs {
			if err := exists[fs[i].key].Err(); err != nil {
				return err
			}
			fs[i].existed = exists[fs[i].key].Val() != 0
			v, err := prev[i].Result()
			if err != nil && !errors.Is(err, redis.Nil) {
				return err
			}
			fs[i].prior = v
		}
		// Bounded optimistic retries on ledger contention only; no data writes
		// have happened yet. No retries on ambiguous transport failures.
		var err error
		for attempt := 0; attempt < seenLedgerAttempts; attempt++ {
			err = s.reserve(ctx, limit, fs)
			if err != redis.TxFailedErr || ctx.Err() != nil {
				break
			}
		}
		if err == redis.TxFailedErr {
			return errLedgerContended
		}
		if err != nil {
			return err
		}
		_, err = tx.TxPipelined(ctx, func(p redis.Pipeliner) error {
			expires := map[string]time.Time{}
			for _, f := range fs {
				if f.admitted {
					p.HSetNX(ctx, f.key, f.field, f.value)
					expires[f.key] = f.expiry
				}
			}
			for k, t := range expires {
				p.ExpireAt(ctx, k, t)
			}
			return nil
		})
		return err
	}, keys...)
}

func (s *SeenStore) writeShared(ctx context.Context, capBytes int64, epoch string, cs []seenCommit, gens []int64, winners []string, authoritative []bool) {
	ctx, cancel := context.WithTimeout(ctx, seenRedisTimeout)
	defer cancel()
	refused := false
	for base := 0; base < len(cs); base += seenBudgetChunk {
		fs := make([]budgetField, min(seenBudgetChunk, len(cs)-base))
		for j := range fs {
			i := base + j
			c := cs[i]
			fs[j] = budgetField{key: seenKey(c.item.ProjectID, epoch, c.item.ScopeID, gens[i], s.genLen(c.item.ScopeID)), field: c.item.ItemHash, value: winners[i], expiry: seenExpireAt(gens[i], s.genLen(c.item.ScopeID))}
		}
		s.redisOps.Add(1)
		err := s.writeChunk(ctx, capBytes, fs)
		// Another collector committing the same keys aborts this EXEC before
		// any write runs. Run the chunk again: what it committed now reads as
		// prior (reused, not written twice); the rest is reserved again. Only
		// a conflict that outlasts every attempt counts as a Redis error.
		for attempt := 1; attempt < seenCommitConflictAttempts && errors.Is(err, redis.TxFailedErr) && ctx.Err() == nil; attempt++ {
			err = s.writeChunk(ctx, capBytes, fs)
		}
		if err != nil {
			s.redisErr.Add(1)
			s.logRateLimited("write", slog.LevelWarn, "trajectory_seen_redis_error", "op", "reserve_and_commit", "err", err)
			if ctx.Err() != nil {
				break
			}
			continue
		}
		for j, f := range fs {
			switch {
			case f.prior != "":
				winners[base+j], authoritative[base+j] = f.prior, true
			case f.admitted:
				authoritative[base+j] = true
			default:
				refused = true
			}
		}
	}
	if refused {
		s.budgetSkips.Add(1)
		s.logRateLimited("reservation", slog.LevelWarn, "trajectory_seen_redis_budget_exceeded", "reason", "shared_admission_refused", "max_bytes", capBytes)
	}
}
