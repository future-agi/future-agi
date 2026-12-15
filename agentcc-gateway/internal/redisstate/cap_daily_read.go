package redisstate

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

// ErrCapDayInvalid is a day or org the cap ledger has no key for.
var ErrCapDayInvalid = errors.New("redisstate: cap day or org is malformed")

// ErrCapStateCorrupt is a stored cap counter that is not a whole number of
// micros. It is reported, never read as zero.
var ErrCapStateCorrupt = errors.New("redisstate: cap counters are malformed")

// CapDayLevel is one cap level's durable counters for one UTC admission day,
// in micro-USD.
type CapDayLevel struct {
	Level       string
	Limit       int64
	Admitted    int64
	Held        int64
	ActivatedAt string
}

// ReadDay returns the levels that have a bucket on the UTC admission day,
// ordered by level. It reads the day's state hash and the org's policy hash in
// one pipelined round trip and writes nothing: a level that was never admitted
// that day has no bucket and is absent. An unreadable store or a malformed
// counter is an error, never zeros.
func (s *CapHoldStore) ReadDay(ctx context.Context, org, day string) ([]CapDayLevel, error) {
	if validOrg(org) != nil {
		return nil, ErrCapDayInvalid
	}
	if _, err := time.Parse("2006-01-02", day); err != nil {
		return nil, ErrCapDayInvalid
	}
	keys, err := s.keys(org, day)
	if err != nil {
		return nil, ErrCapDayInvalid
	}
	var state, policies map[string]string
	err = s.store.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		stateCmd := pipe.HGetAll(ctx, keys[0])
		policyCmd := pipe.HGetAll(ctx, keys[4])
		if _, err := pipe.Exec(ctx); err != nil {
			return err
		}
		state, policies = stateCmd.Val(), policyCmd.Val()
		return nil
	})
	if err != nil {
		return nil, err
	}
	levels := make([]CapDayLevel, 0, len(state)/3)
	for field, raw := range state {
		level, ok := strings.CutPrefix(field, "limit:")
		if !ok {
			continue
		}
		limit, err := capMicros(raw)
		if err != nil {
			return nil, fmt.Errorf("%w: limit of %s", ErrCapStateCorrupt, level)
		}
		admitted, err := capMicros(state["spent:"+level])
		if err != nil {
			return nil, fmt.Errorf("%w: spent of %s", ErrCapStateCorrupt, level)
		}
		held, err := capMicros(state["held:"+level])
		if err != nil {
			return nil, fmt.Errorf("%w: held of %s", ErrCapStateCorrupt, level)
		}
		levels = append(levels, CapDayLevel{
			Level: level, Limit: limit, Admitted: admitted, Held: held,
			ActivatedAt: policies["activation:"+level],
		})
	}
	sort.Slice(levels, func(i, j int) bool { return levels[i].Level < levels[j].Level })
	return levels, nil
}

// capMicros parses a stored counter: a plain non-negative integer.
func capMicros(raw string) (int64, error) {
	if raw == "" || raw[0] == '+' || raw[0] == '-' {
		return 0, ErrCapStateCorrupt
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return 0, ErrCapStateCorrupt
	}
	return v, nil
}
