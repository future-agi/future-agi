package credits

import (
	"context"
	"fmt"
	"reflect"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// saysAvailable is a store that says it can be asked and then refuses each call,
// as one does while another caller tests whether Redis is back.
type saysAvailable struct{ *fakeTTLKeyRedis }

func (saysAvailable) Available() bool { return true }

// A prepaid key works the same when the store says it is away and when it only
// refuses the calls: the same answers, the same balance, and each charge reaches
// the store once when it is back.
func TestARefusingStoreIsTreatedAsOneThatIsAway(t *testing.T) {
	run := func(wrap func(*fakeTTLKeyRedis) RedisCreditBackend) (got []string) {
		ks := newKeyStore()
		key := findKey(ks, "managed")
		store := newFakeTTLKeyRedis(key.ID, auth.USDToMicros(10), time.Now())
		p := New(true, ks)
		p.SetRedisCredit(wrap(store))
		call := func(name, estimate, cost string, cacheHit bool) {
			rc := makeRC(key.ID, "managed")
			defer rc.Release()
			rc.RequestID, rc.StartTime = name, time.Now()
			rc.Metadata["billing_estimate"], rc.Metadata["cost"] = estimate, cost
			rc.Flags.CacheHit = cacheHit
			answer := "served"
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				answer = res.Error.Code
			} else {
				p.ProcessResponse(context.Background(), rc)
			}
			got = append(got, fmt.Sprintf("%s: %s, key %d, store %d", name, answer, key.BalanceMicros(), store.balances[key.ID]))
		}
		store.available = false
		call("paid", "3", "2.5", false)
		call("cached", "3", "2.5", true)
		call("too large", "8", "8", false)
		store.available = true
		call("store is back", "2", "1", false)
		call("after it", "2", "1", false)
		return got
	}
	want := []string{
		"paid: served, key 7500000, store 10000000",
		"cached: served, key 7500000, store 10000000",
		"too large: payment_required, key 7500000, store 10000000",
		"store is back: served, key 6500000, store 6500000",
		"after it: served, key 5500000, store 5500000",
	}
	for name, wrap := range map[string]func(*fakeTTLKeyRedis) RedisCreditBackend{
		"away":     func(s *fakeTTLKeyRedis) RedisCreditBackend { return s },
		"refusing": func(s *fakeTTLKeyRedis) RedisCreditBackend { return saysAvailable{s} },
	} {
		t.Run(name, func(t *testing.T) {
			if got := run(wrap); !reflect.DeepEqual(got, want) {
				t.Errorf("got  %q\nwant %q", got, want)
			}
		})
	}
}
