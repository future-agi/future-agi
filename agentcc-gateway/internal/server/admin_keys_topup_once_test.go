package server

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// topUpGateway is a gateway with one prepaid key. It reaches the test Redis over
// a proxy that can lose the answer to a top-up after Redis has run it.
type topUpGateway struct {
	h      *KeyHandlers
	keys   *auth.KeyStore
	id     string
	rdb    *redis.Client // not over the proxy
	key    string        // of the balance
	breaks atomic.Int32  // how many answers end with the connection
	keeps  atomic.Int32  // how many answers never arrive
	away   atomic.Bool   // no connection gets through
	sent   atomic.Int32
}

func newTopUpGateway(t *testing.T, prefix string) *topUpGateway {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	g := &topUpGateway{rdb: redis.NewClient(&redis.Options{Addr: addr, DB: db})}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go g.proxy(conn, addr)
		}
	}()
	client, err := redisstate.NewClient(redisstate.Config{Address: ln.Addr().String(), DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	g.keys = auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Name: "prepaid", Key: "sk-topup-once", KeyType: "managed", CreditBalance: 10}}}, false)
	g.id = g.keys.List()[0].ID
	g.key = prefix + g.id
	g.h = NewKeyHandlers(g.keys, "admin")
	g.h.SetCreditStore(redisstate.NewCreditStore(client, prefix))
	ctx := context.Background()
	if err := g.rdb.Set(ctx, g.key, 10_000_000, time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if keys := g.rdb.Keys(ctx, prefix+"*").Val(); len(keys) > 0 {
			g.rdb.Del(ctx, keys...)
		}
		g.rdb.Close()
		client.Close()
		ln.Close()
	})
	return g
}

func (g *topUpGateway) proxy(conn net.Conn, addr string) {
	defer conn.Close()
	server, err := net.Dial("tcp", addr)
	if err != nil {
		return
	}
	defer server.Close()
	var topUp atomic.Bool
	go func() {
		defer server.Close()
		buf := make([]byte, 1<<16)
		for {
			n, err := conn.Read(buf)
			if err != nil || g.away.Load() {
				conn.Close()
				return
			}
			// A script that names the balance is the top-up: no call runs here.
			if cmd := string(buf[:n]); strings.HasPrefix(cmd, "*") && strings.Contains(cmd, "\r\neval") && strings.Contains(cmd, "\r\n"+g.key+"\r\n") {
				topUp.Store(true)
			}
			if _, err := server.Write(buf[:n]); err != nil {
				return
			}
		}
	}()
	buf := make([]byte, 1<<16)
	for {
		n, err := server.Read(buf)
		if err != nil {
			return
		}
		// NOSCRIPT: not run yet, go-redis sends the whole script next.
		if !strings.HasPrefix(string(buf[:n]), "-NOSCRIPT") && topUp.Swap(false) {
			g.sent.Add(1)
			if g.breaks.Add(-1) >= 0 {
				return
			}
			if g.keeps.Add(-1) >= 0 {
				continue
			}
		}
		if _, err := conn.Write(buf[:n]); err != nil {
			return
		}
	}
}

type topUpAnswer struct {
	status  int
	Balance float64 `json:"credit_balance"`
	Error   struct {
		Code    string `json:"code"`
		Message string `json:"message"`
	} `json:"error"`
}

func (g *topUpGateway) topUp(t *testing.T, amount, idempotencyKey string) (a topUpAnswer) {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, "/-/keys/"+g.id+"/credits?key_id="+g.id, strings.NewReader(`{"amount":`+amount+`}`))
	req.Header.Set("Authorization", "Bearer admin")
	if idempotencyKey != "" {
		req.Header.Set("Idempotency-Key", idempotencyKey)
	}
	w := httptest.NewRecorder()
	g.h.AddCredits(w, req)
	if err := json.Unmarshal(w.Body.Bytes(), &a); err != nil {
		t.Errorf("answer %q: %v", w.Body, err)
	}
	a.status = w.Code
	return a
}

// want checks the balance that Redis and the gateway have.
func (g *topUpGateway) want(t *testing.T, redisUSD, gatewayUSD float64) {
	t.Helper()
	got, err := g.rdb.Get(context.Background(), g.key).Int64()
	if err != nil {
		t.Fatal(err)
	}
	if own := g.keys.Get(g.id).BalanceUSD(); auth.MicrosToUSD(got) != redisUSD || own != gatewayUSD {
		t.Errorf("balance %v in Redis and %v in the gateway, want %v and %v", auth.MicrosToUSD(got), own, redisUSD, gatewayUSD)
	}
}

func topUpPrefix() string { return "test:topup-once:" + middleware.NewID() + ":" }

func TestTopUpWhoseAnswerIsLostAddsOnce(t *testing.T) {
	const doubt = "Redis did not confirm the top-up. It may have been applied. Send it again with "
	named := regexp.MustCompile(`^` + regexp.QuoteMeta(doubt) + `Idempotency-Key (\w+)\.$`)
	for _, key := range []string{"", "mine"} {
		for name, lose := range map[string]func(*topUpGateway, int32){
			"the connection breaks":    func(g *topUpGateway, n int32) { g.breaks.Store(n) },
			"the answer never arrives": func(g *topUpGateway, n int32) { g.keeps.Store(n) },
		} {
			t.Run(name+" once, key "+strconv.Quote(key), func(t *testing.T) {
				g := newTopUpGateway(t, topUpPrefix())
				lose(g, 1)
				if a := g.topUp(t, "5", key); a.status != http.StatusOK || a.Balance != 15 {
					t.Errorf("answer %+v, want 200 with 15", a)
				}
				if n := g.sent.Load(); n != 2 {
					t.Errorf("Redis ran the top-up %d times, want 2: the test lost no answer", n)
				}
				g.want(t, 15, 15)
			})
			t.Run(name+" each time, key "+strconv.Quote(key), func(t *testing.T) {
				g := newTopUpGateway(t, topUpPrefix())
				lose(g, 100)
				a := g.topUp(t, "5", key)
				again := key
				if m := named.FindStringSubmatch(a.Error.Message); key == "" && m != nil {
					again = m[1]
				}
				if a.status != http.StatusServiceUnavailable || again == "" || key != "" && a.Error.Message != doubt+"the same Idempotency-Key." {
					t.Errorf("answer %+v", a)
				}
				g.want(t, 15, 10)
				lose(g, 0)
				if a := g.topUp(t, "5", again); a.status != http.StatusOK || a.Balance != 15 {
					t.Errorf("sent again: %+v, want 200 with 15", a)
				}
				g.want(t, 15, 15)
			})
		}
	}
}

func TestTopUpRepeatReturnsTheBalanceOfNow(t *testing.T) {
	g := newTopUpGateway(t, topUpPrefix())
	ctx := context.Background()
	if a := g.topUp(t, "5", "k"); a.status != http.StatusOK || a.Balance != 15 {
		t.Fatalf("top-up: %+v", a)
	}
	g.rdb.DecrBy(ctx, g.key, 2_000_000) // calls on the key
	if a := g.topUp(t, "5", "k"); a.status != http.StatusOK || a.Balance != 13 {
		t.Errorf("repeat: %+v, want 200 with 13", a)
	}
	g.want(t, 13, 13)

	// What a gateway before this version recorded has no amount to compare.
	g.rdb.Set(ctx, g.key+":topup:old", 15_000_000, time.Minute)
	if a := g.topUp(t, "7", "old"); a.status != http.StatusOK || a.Balance != 13 {
		t.Errorf("repeat of an old top-up: %+v, want 200 with 13", a)
	}
	g.want(t, 13, 13)
	if ttl := g.rdb.TTL(ctx, g.key+":topup:k").Val(); ttl < 23*time.Hour || ttl > 24*time.Hour {
		t.Errorf("the record lives %v, want 24h", ttl)
	}
}

func TestTopUpKeyWithAnotherAmountIsRefused(t *testing.T) {
	g := newTopUpGateway(t, topUpPrefix())
	if a := g.topUp(t, "5", "k"); a.status != http.StatusOK {
		t.Fatalf("top-up: %+v", a)
	}
	if a := g.topUp(t, "7", "k"); a.status != http.StatusUnprocessableEntity || a.Error.Code != "idempotency_key_reused" {
		t.Errorf("another amount: %+v, want 422 idempotency_key_reused", a)
	}
	g.want(t, 15, 15)
	if a := g.topUp(t, "7", "k2"); a.status != http.StatusOK || a.Balance != 22 {
		t.Errorf("another key: %+v, want 200 with 22", a)
	}
}

// Two gateways get the same top-up at the same moment, several times.
func TestTopUpSentToTwoGatewaysAtOnceAddsOnce(t *testing.T) {
	prefix := topUpPrefix()
	a, b := newTopUpGateway(t, prefix), newTopUpGateway(t, prefix)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := range 20 {
		g := a
		if i%2 == 1 {
			g = b
		}
		wg.Go(func() {
			<-start
			if r := g.topUp(t, "5", "k"); r.status != http.StatusOK || r.Balance != 15 {
				t.Errorf("answer %+v, want 200 with 15", r)
			}
		})
	}
	close(start)
	wg.Wait()
	a.want(t, 15, 15)
	b.want(t, 15, 15)
}

// Only when nothing was sent does the answer say that nothing was added.
func TestTopUpSaysNotAppliedOnlyWhenNothingWasSent(t *testing.T) {
	g := newTopUpGateway(t, topUpPrefix())
	g.away.Store(true)
	for i := range 3 { // then the breaker opens
		if a := g.topUp(t, "5", "k"); a.status != http.StatusServiceUnavailable || !strings.Contains(a.Error.Message, "may have been applied") {
			t.Errorf("call %d without an answer: %+v", i, a)
		}
	}
	g.away.Store(false)
	if a := g.topUp(t, "5", "k"); a.status != http.StatusServiceUnavailable || a.Error.Message != "Redis credit store is unavailable; top-up was not applied" {
		t.Errorf("with an open breaker: %+v", a)
	}
	if n := g.sent.Load(); n != 0 {
		t.Errorf("%d top-ups sent", n)
	}
	g.want(t, 10, 10)
}
