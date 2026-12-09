package server

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const capDailyOrg = "org-cap-daily"

func capDailyDay(offset int) string {
	return time.Now().UTC().AddDate(0, 0, offset).Format("2006-01-02")
}

// commandRecorder is a Redis hook that remembers every command name sent.
type commandRecorder struct {
	mu    sync.Mutex
	names []string
}

func (c *commandRecorder) record(cmds ...redis.Cmder) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, cmd := range cmds {
		c.names = append(c.names, strings.ToLower(cmd.Name()))
	}
}

func (c *commandRecorder) reset() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.names = nil
}

func (c *commandRecorder) seen() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]string(nil), c.names...)
}

func (c *commandRecorder) DialHook(next redis.DialHook) redis.DialHook { return next }

func (c *commandRecorder) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		c.record(cmd)
		return next(ctx, cmd)
	}
}

func (c *commandRecorder) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		c.record(cmds...)
		return next(ctx, cmds)
	}
}

// capDailyFixture is a gateway whose daily reader is the real Redis cap store,
// after one settled reservation for agent:a1 and one open hold for key_id:k1.
type capDailyFixture struct {
	g        *accessGateway
	store    *redisstate.CapHoldStore
	recorder *commandRecorder
	rdb      redis.UniversalClient
	prefix   string
}

func newCapDailyFixture(t *testing.T) *capDailyFixture {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("skipping: TEST_REDIS_ADDR is not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Skipf("skipping: Redis not available at %s: %v", addr, err)
	}
	prefix := "test:capdaily:" + strings.ReplaceAll(t.Name(), "/", "_") + ":" + time.Now().UTC().Format("150405.000000000") + ":"
	store := redisstate.NewBudgetStore(client, prefix).CapHolds()
	rec := &commandRecorder{}
	client.Redis().AddHook(rec)
	t.Cleanup(func() {
		ctx := context.Background()
		iter := client.Redis().Scan(ctx, 0, prefix+"*", 1000).Iterator()
		var keys []string
		for iter.Next(ctx) {
			keys = append(keys, iter.Val())
		}
		if len(keys) > 0 {
			client.Redis().Del(ctx, keys...)
		}
	})
	g := newAccessGateway(t, false, nil)
	g.srv.SetCapDailyReader(store)
	return &capDailyFixture{g: g, store: store, recorder: rec, rdb: client.Redis(), prefix: prefix}
}

func (f *capDailyFixture) seed(t *testing.T, day string) {
	t.Helper()
	ctx := context.Background()
	activated := day + "T00:00:00Z"
	until := time.Now().Add(time.Minute)
	res, err := f.store.Reserve(ctx, capDailyOrg, day, "n-a1", 1,
		[]redisstate.CapBucket{{Level: "agent:a1", Limit: 1000000, Amount: 300000, ActivatedAt: activated}}, until)
	if err != nil || res.Status != "ok" {
		t.Fatalf("reserve agent: %+v %v", res, err)
	}
	if err := f.store.Complete(ctx, capDailyOrg, day, "n-a1",
		[]redisstate.CapBucket{{Level: "agent:a1", Amount: 250000}}); err != nil {
		t.Fatal(err)
	}
	res, err = f.store.Reserve(ctx, capDailyOrg, day, "n-k1", 1,
		[]redisstate.CapBucket{{Level: "key_id:k1", Limit: 500000, Amount: 120000, ActivatedAt: activated}}, until)
	if err != nil || res.Status != "ok" {
		t.Fatalf("reserve key: %+v %v", res, err)
	}
}

// dump is every key under the fixture prefix with its fields, so a read can be
// shown to leave the ledger unchanged.
func (f *capDailyFixture) dump(t *testing.T) map[string]map[string]string {
	t.Helper()
	ctx := context.Background()
	out := map[string]map[string]string{}
	iter := f.rdb.Scan(ctx, 0, f.prefix+"*", 1000).Iterator()
	for iter.Next(ctx) {
		key := iter.Val()
		switch f.rdb.Type(ctx, key).Val() {
		case "hash":
			out[key] = f.rdb.HGetAll(ctx, key).Val()
		case "zset":
			fields := map[string]string{}
			for _, z := range f.rdb.ZRangeWithScores(ctx, key, 0, -1).Val() {
				fields[z.Member.(string)] = time.Duration(z.Score).String()
			}
			out[key] = fields
		default:
			out[key] = map[string]string{"": f.rdb.Get(ctx, key).Val()}
		}
	}
	return out
}

type capDailyBody struct {
	Day         string `json:"day"`
	DayBoundary string `json:"day_boundary"`
	Levels      []struct {
		Level          string  `json:"level"`
		LimitMicros    int64   `json:"limit_micros"`
		AdmittedMicros int64   `json:"admitted_micros"`
		HeldMicros     int64   `json:"held_micros"`
		ActivatedAt    *string `json:"activated_at"`
	} `json:"levels"`
}

func capErrorCode(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("error body %q: %v", w.Body.String(), err)
	}
	return body.Error.Code
}

func TestCapDailyReportsAdmittedAndHeldMicros(t *testing.T) {
	f := newCapDailyFixture(t)
	day := capDailyDay(0)
	f.seed(t, day)

	w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily?day="+day, true)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	var got capDailyBody
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.Day != day || got.DayBoundary != "UTC" || len(got.Levels) != 2 {
		t.Fatalf("answer %s", w.Body.String())
	}
	want := map[string][3]int64{
		"agent:a1":  {1000000, 250000, 0},
		"key_id:k1": {500000, 0, 120000},
	}
	for _, l := range got.Levels {
		exp, ok := want[l.Level]
		if !ok || l.LimitMicros != exp[0] || l.AdmittedMicros != exp[1] || l.HeldMicros != exp[2] {
			t.Fatalf("level %+v, want %v", l, exp)
		}
		if l.ActivatedAt == nil || *l.ActivatedAt != day+"T00:00:00Z" {
			t.Fatalf("activated_at of %s = %v", l.Level, l.ActivatedAt)
		}
		delete(want, l.Level)
	}
	if got.Levels[0].Level > got.Levels[1].Level {
		t.Fatalf("levels are not ordered: %s", w.Body.String())
	}
	// Every counter is a JSON integer, never a float, an exponent or a string.
	var raw struct {
		Levels []map[string]json.RawMessage `json:"levels"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &raw); err != nil {
		t.Fatal(err)
	}
	for _, l := range raw.Levels {
		for _, name := range []string{"limit_micros", "admitted_micros", "held_micros"} {
			if strings.ContainsAny(string(l[name]), ".eE\"") {
				t.Fatalf("%s is not an integer: %s", name, l[name])
			}
		}
	}
}

func TestCapDailyLevelWithoutBucketThatDayIsAbsent(t *testing.T) {
	f := newCapDailyFixture(t)
	f.seed(t, capDailyDay(0))

	w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily?day="+capDailyDay(-1), true)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), `"levels":[]`) {
		t.Fatalf("a day with no bucket must list no level, as an empty array: %s", w.Body.String())
	}
}

func TestCapDailyRefusesBadDays(t *testing.T) {
	f := newCapDailyFixture(t)
	for name, query := range map[string]string{
		"missing":      "",
		"empty":        "?day=",
		"short":        "?day=2026-1-1",
		"compact":      "?day=20261027",
		"words":        "?day=yesterday",
		"timestamp":    "?day=" + capDailyDay(0) + "T00:00:00Z",
		"eight_back":   "?day=" + capDailyDay(-8),
		"future":       "?day=" + capDailyDay(1),
		"far_future":   "?day=2999-01-01",
		"not_a_date":   "?day=2026-02-30",
		"two_values":   "?day=" + capDailyDay(0) + "&day=" + capDailyDay(-1),
		"unknown_flag": "?day=" + capDailyDay(0) + "&org=other",
	} {
		w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily"+query, true)
		if w.Code != http.StatusBadRequest || capErrorCode(t, w) != "invalid_day" {
			t.Errorf("%s: status %d code %q: %s", name, w.Code, capErrorCode(t, w), w.Body.String())
		}
	}
	// Seven days back is the oldest day still readable.
	if w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily?day="+capDailyDay(-7), true); w.Code != http.StatusOK {
		t.Errorf("seven days back: status %d: %s", w.Code, w.Body.String())
	}
}

func TestCapDailyNeedsTheAdminCredential(t *testing.T) {
	f := newCapDailyFixture(t)
	day := capDailyDay(0)
	f.seed(t, day)
	path := "/-/orgs/" + capDailyOrg + "/caps/daily?day=" + day
	if w := f.g.get(t, path, false); w.Code != http.StatusUnauthorized {
		t.Fatalf("no credential: status %d", w.Code)
	}
	req := httptest.NewRequest(http.MethodGet, path, nil)
	req.Header.Set("Authorization", "Bearer not-the-admin-token")
	w := httptest.NewRecorder()
	f.g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("wrong credential: status %d", w.Code)
	}
	if strings.Contains(w.Body.String(), "agent:a1") {
		t.Fatalf("a refused call must not disclose levels: %s", w.Body.String())
	}
	// A missing day is judged only after the credential.
	if w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily", false); w.Code != http.StatusUnauthorized {
		t.Fatalf("no credential and no day: status %d", w.Code)
	}
}

func TestCapDailyReadChangesNothing(t *testing.T) {
	f := newCapDailyFixture(t)
	day := capDailyDay(0)
	f.seed(t, day)
	before := f.dump(t)
	f.recorder.reset()

	for i := 0; i < 3; i++ {
		if w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily?day="+day, true); w.Code != http.StatusOK {
			t.Fatalf("status %d: %s", w.Code, w.Body.String())
		}
	}
	seen := f.recorder.seen()
	if len(seen) == 0 {
		t.Fatal("the read reached no Redis command")
	}
	for _, name := range seen {
		switch name {
		case "hgetall", "hget", "hmget", "hkeys", "hvals", "exists", "get", "zrange", "type":
		default:
			t.Errorf("read issued the non-read command %q", name)
		}
	}
	if after := f.dump(t); !mapsEqual(before, after) {
		t.Fatalf("a read changed the ledger:\nbefore %v\nafter  %v", before, after)
	}
	// Looking admitted nothing: the counters answer the same again.
	w := f.g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily?day="+day, true)
	if !strings.Contains(w.Body.String(), `"admitted_micros":250000`) {
		t.Fatalf("counters moved: %s", w.Body.String())
	}
}

func mapsEqual(a, b map[string]map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, av := range a {
		bv, ok := b[k]
		if !ok || len(av) != len(bv) {
			return false
		}
		for f, v := range av {
			if bv[f] != v {
				return false
			}
		}
	}
	return true
}

type failingCapReader struct{ err error }

func (r failingCapReader) ReadDay(context.Context, string, string) ([]redisstate.CapDayLevel, error) {
	return nil, r.err
}

func TestCapDailyUnreachableStoreIsUnavailableNeverZeros(t *testing.T) {
	g := newAccessGateway(t, false, nil)
	day := capDailyDay(0)
	path := "/-/orgs/" + capDailyOrg + "/caps/daily?day=" + day

	g.srv.SetCapDailyReader(failingCapReader{errors.New("dial tcp: connection refused")})
	w := g.get(t, path, true)
	if w.Code != http.StatusServiceUnavailable || capErrorCode(t, w) != "cap_state_unavailable" {
		t.Fatalf("status %d code %q: %s", w.Code, capErrorCode(t, w), w.Body.String())
	}
	if strings.Contains(w.Body.String(), "levels") || strings.Contains(w.Body.String(), "refused") {
		t.Fatalf("an unavailable store answers no counters and no cause: %s", w.Body.String())
	}

	// A real store whose Redis is not listening behaves the same.
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	ln.Close()
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 200 * time.Millisecond})
	if err != nil {
		t.Skipf("client for a closed port: %v", err)
	}
	g.srv.SetCapDailyReader(redisstate.NewBudgetStore(client, "test:capdaily:down:").CapHolds())
	w = g.get(t, path, true)
	if w.Code != http.StatusServiceUnavailable || capErrorCode(t, w) != "cap_state_unavailable" {
		t.Fatalf("closed port: status %d code %q: %s", w.Code, capErrorCode(t, w), w.Body.String())
	}
}

func TestCapDailyWithoutAStoreIsUnavailable(t *testing.T) {
	g := newAccessGateway(t, false, nil)
	w := g.get(t, "/-/orgs/"+capDailyOrg+"/caps/daily?day="+capDailyDay(0), true)
	if w.Code != http.StatusServiceUnavailable || capErrorCode(t, w) != "cap_state_unavailable" {
		t.Fatalf("status %d code %q: %s", w.Code, capErrorCode(t, w), w.Body.String())
	}
}
