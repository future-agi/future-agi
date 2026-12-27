package redisstate

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/keyscope"
)

// A cost whose booking had no answer is sent again, and counts once: on a run, on the
// budget of an organization and on that of a key.
func TestBookingCountsOnceAfterAFault(t *testing.T) {
	ctx, now := context.Background(), time.Now()
	type counter struct {
		book  func()
		spent func() int64
	}
	key := func(period, stored string) func(*faultyRedis) counter {
		return func(c *faultyRedis) counter {
			s := keyscope.NewSpend(NewBudgetStore(c.Client, c.prefix))
			b := keyscope.Budget{Period: period}
			return counter{func() { s.Record("org", "key", b, 100, now) }, func() int64 {
				// What Redis has, without this gateway's own count.
				usd, _, _ := NewBudgetStore(c.Client, c.prefix).GetSpend("org", "agent_key", "key", stored)
				return usdToMicros(usd)
			}}
		}
	}
	counters := map[string]func(*faultyRedis) counter{
		"run": func(c *faultyRedis) counter {
			s := NewAgentBudgetStore(c.Client, c.prefix)
			return counter{func() {
				if _, err := s.Settle(ctx, "org", "run", "call", 100, time.Hour); err != nil {
					t.Error(err)
				}
			}, func() int64 {
				st, err := s.Peek(ctx, "org", "run")
				if err != nil {
					t.Fatal(err)
				}
				return st.SpentMicros
			}}
		},
		"organization": func(c *faultyRedis) counter {
			s := NewBudgetStore(c.Client, c.prefix)
			return counter{func() { s.RecordSpend("org", "org", "", "monthly", "model", 0.0001) }, func() int64 {
				usd, models, _ := s.GetSpend("org", "org", "", "monthly")
				if models["model"] != usd {
					t.Errorf("the model has %v of %v", models["model"], usd)
				}
				return usdToMicros(usd)
			}}
		},
		"key, daily": key("daily", "daily"),
		"key, grant": key("grant", "total"),
	}
	for name, open := range counters {
		for fault, inject := range map[string]func(*faultyRedis, string){
			"the answer is lost": (*faultyRedis).lose, "the command is lost": (*faultyRedis).reset, "no answer comes": (*faultyRedis).hush,
		} {
			t.Run(name+", "+fault, func(t *testing.T) {
				c := newFaultyRedis(t)
				n := open(c)
				n.book() // brings the script to Redis
				inject(c, "evalsha")
				n.book()
				if c.lost.Load() != 1 {
					t.Fatalf("%d faults, want 1", c.lost.Load())
				}
				n.book()
				if got := n.spent(); got != 300 {
					t.Errorf("%d counted for 3 costs of 100", got)
				}
				markers, err := c.Redis().Keys(ctx, c.prefix+"*sent:*").Result()
				if err != nil || len(markers) != 3 {
					t.Fatalf("markers %v (%v), want one for each cost", markers, err)
				}
				for _, m := range markers {
					if left := c.Redis().TTL(ctx, m).Val(); left <= time.Minute || left > 2*time.Minute {
						t.Errorf("a marker stays for %v", left)
					}
				}
			})
		}
	}
}

// The keys of one script have one slot, so that a Redis in cluster mode runs it.
func TestMarkerHasTheSlotOfItsCounter(t *testing.T) {
	ctx := context.Background()
	// slot is the part of a key that decides on its slot.
	slot := func(key string) string {
		if _, rest, ok := strings.Cut(key, "{"); ok {
			if tag, _, ok := strings.Cut(rest, "}"); ok && tag != "" {
				return tag
			}
		}
		return key
	}
	count := func(level, name string) func(*Client, string) {
		return func(c *Client, prefix string) {
			s := NewBudgetStore(c, prefix)
			s.RecordSpend("org", level, name, "total", "model", 0.0001)
			if usd, _, ok := s.GetSpend("org", level, name, "total"); usdToMicros(usd) != 100 {
				t.Errorf("%s %q: %v counted of 0.0001 (%v)", level, name, usd, ok)
			}
		}
	}
	for name, book := range map[string]func(*Client, string){
		"run": func(c *Client, prefix string) {
			if _, err := NewAgentBudgetStore(c, prefix).Settle(ctx, "org", "run", "call", 100, time.Hour); err != nil {
				t.Fatal(err)
			}
		},
		"organization":            count("org", ""),
		"key":                     count("agent_key", "key"),
		"open brace":              count("user", "a{b"),
		"closed brace, no marker": count("user", "a}b"),
		"both braces, no marker":  count("user", "{a}b"),
	} {
		t.Run(name, func(t *testing.T) {
			c, prefix := r7Client(t)
			book(c, prefix)
			keys, err := c.Redis().Keys(ctx, prefix+"*").Result()
			want := 2
			if strings.HasSuffix(name, "no marker") {
				want = 1
			}
			if err != nil || len(keys) != want {
				t.Fatalf("keys %v (%v), want %d", keys, err, want)
			}
			for _, k := range keys {
				if slot(k) != slot(keys[0]) {
					t.Errorf("%q and %q have two slots", k, keys[0])
				}
			}
		})
	}
}

// Two costs of one call count both: an id is one of the booking, not of the call.
func TestTwoCostsOfOneCallCountBoth(t *testing.T) {
	ctx := context.Background()
	c, prefix := r7Client(t)
	s := NewAgentBudgetStore(c, prefix)
	for range 2 {
		if _, err := s.Settle(ctx, "org", "run", "call", 100, time.Hour); err != nil {
			t.Fatal(err)
		}
	}
	st, err := s.Void(ctx, "org", "run", "call", time.Hour)
	if err != nil || st.SpentMicros != 200 {
		t.Fatalf("%d counted for two costs of 100 (%v)", st.SpentMicros, err)
	}
}

// A call that cost nothing leaves no marker.
func TestNoMarkerForACostOfZero(t *testing.T) {
	ctx := context.Background()
	c, prefix := r7Client(t)
	if _, ok := NewBudgetStore(c, prefix).RecordSpend("org", "org", "", "monthly", "", 0); !ok {
		t.Fatal("not recorded")
	}
	if _, err := NewAgentBudgetStore(c, prefix).Settle(ctx, "org", "run", "call", 0, time.Hour); err != nil {
		t.Fatal(err)
	}
	if markers, err := c.Redis().Keys(ctx, prefix+"*sent:*").Result(); err != nil || len(markers) != 0 {
		t.Fatalf("markers %v (%v)", markers, err)
	}
}
