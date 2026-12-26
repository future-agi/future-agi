package redisstate

import (
	"context"
	"errors"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
)

// CallMarkStore is finalcost.Marks in Redis, shared by all replicas. It has keys of its
// own, laid out and read like those of FinalCostStore, so that the calls that run count
// for no limit of those that wait:
//
//	mc:{final_cost}:sent:due, :calls, :claims, :saved
//	mc:{final_cost}:sent:numbers  hash, call -> finalcost.Mark.Number
//
// The keys end markKeysTTL after the last mark, for a gateway that reads them no more.
type CallMarkStore struct {
	store *FinalCostStore
}

var _ finalcost.Marks = (*CallMarkStore)(nil)

const (
	callMarkName = "mc:{final_cost}:sent:"
	markKeysTTL  = billing.SettledMarkerTTL
)

// NewCallMarkStore returns the store over client. prefix is "" in a gateway.
func NewCallMarkStore(client *Client, prefix string) *CallMarkStore {
	s := finalCostStore(client, prefix, callMarkName)
	s.keys = append(s.keys, prefix+callMarkName+"numbers")
	return &CallMarkStore{store: s}
}

// markKeys are the keys that have something of a call with a mark, the sorted set first.
func (s *ManagedCreditStore) markKeys() []string {
	base := s.prefix + callMarkName
	return []string{base + "due", base + "calls", base + "claims", base + "saved", base + "numbers"}
}

// KEYS: markKeys. ARGV: call.
const endCallMark = `
redis.call('ZREM', KEYS[1], ARGV[1])
for i = 2, #KEYS do redis.call('HDEL', KEYS[i], ARGV[1]) end
return 1
`

// KEYS: markKeys. ARGV: call, record, due, sent, number, life of the keys (ms).
var putCallMark = redis.NewScript(`
if tonumber(redis.call('HGET', KEYS[5], ARGV[1]) or 0) >= tonumber(ARGV[5]) then return 0 end
redis.call('HSET', KEYS[2], ARGV[1], ARGV[2])
redis.call('HSET', KEYS[4], ARGV[1], ARGV[4])
redis.call('HSET', KEYS[5], ARGV[1], ARGV[5])
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[1])
for _, key in ipairs(KEYS) do redis.call('PEXPIRE', key, ARGV[6]) end
return 1
`)

// Put implements finalcost.Marks. It returns billing.ErrNotSent when Redis has surely not
// got the mark. Its failure is no reason to refuse calls (Client.DoAside).
func (m *CallMarkStore) Put(ctx context.Context, mark finalcost.Mark) error {
	if err := validOrg(mark.OrgID); err != nil {
		return errors.Join(billing.ErrNotSent, err)
	}
	client := m.store.redis.client
	if client == nil {
		return billing.ErrNotSent
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), managedOpTimeout)
	defer cancel()
	call := finalCostCall(finalcost.Record{OrgID: mark.OrgID, HoldID: mark.HoldID})
	err := client.DoAside(func(rdb redis.UniversalClient) error {
		return putCallMark.Run(ctx, rdb, m.store.redis.markKeys(), call, mark.Record, mark.Due.UnixMilli(),
			mark.SentAt.UnixMilli(), mark.Number, markKeysTTL.Milliseconds()).Err()
	})
	if errors.Is(err, ErrCircuitOpen) {
		return billing.ErrNotSent
	}
	return err
}

// Claim implements finalcost.Marks.
func (m *CallMarkStore) Claim(ctx context.Context, now, leaseEnd time.Time) (*finalcost.Claim, error) {
	return m.store.Claim(ctx, now, leaseEnd)
}

// End implements finalcost.Marks.
func (m *CallMarkStore) End(ctx context.Context, c *finalcost.Claim) error {
	return m.store.End(ctx, c)
}
