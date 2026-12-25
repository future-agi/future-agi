package redisstate

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// faultyRedis is a client whose connections to Redis go through a relay that can
// lose an answer, or leave the open connections at a server that is no longer the
// one that takes writes.
type faultyRedis struct {
	link           atomic.Pointer[string] // of the replica to its primary, "connect" when it is nil
	noRole, noInfo atomic.Bool            // the user may not ask for them
	*Client
	prefix  string
	word    atomic.Pointer[string]
	unsent  atomic.Bool  // the command with word does not reach Redis at all
	opened  atomic.Int64 // connections so far
	demoted atomic.Int64 // the connections up to this one lead to a read-only replica
	mixed   atomic.Bool  // every second connection leads to one
	atOnce  atomic.Int32 // the replica answers when it has got so many commands
	stale   atomic.Int32 // reads that the replica answered
	lost    atomic.Int32 // answers that were lost
	refused atomic.Int32 // commands that the replica refused
}

// lose lets the next command with word run in Redis, and ends its connection before
// the answer.
func (f *faultyRedis) lose(word string) { f.unsent.Store(false); f.word.Store(&word) }

// reset ends the connection of the next command with word before Redis gets it.
func (f *faultyRedis) reset(word string) { f.unsent.Store(true); f.word.Store(&word) }

// failover makes every connection that is open now lead to a read-only replica.
func (f *faultyRedis) failover() { f.demoted.Store(f.opened.Load()) }

func newFaultyRedis(t *testing.T) *faultyRedis {
	t.Helper()
	_, prefix := r7Client(t)
	f := &faultyRedis{prefix: prefix}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			client, err := ln.Accept()
			if err != nil {
				return
			}
			go f.relay(client, f.opened.Add(1))
		}
	}()
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	f.Client, err = NewClient(Config{Address: ln.Addr().String(), DB: db, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	return f
}

func (f *faultyRedis) relay(client net.Conn, number int64) {
	defer client.Close()
	server, err := net.Dial("tcp", os.Getenv("TEST_REDIS_ADDR"))
	if err != nil {
		return
	}
	defer server.Close()
	var cut atomic.Bool
	go func() {
		defer server.Close()
		buf := make([]byte, 1<<16)
		for {
			n, err := client.Read(buf)
			if err != nil {
				return
			}
			sent := string(buf[:n])
			replica := number <= f.demoted.Load() || f.mixed.Load() && number%2 == 0
			if answer := f.role(commandName(buf[:n]), replica); answer != "" {
				if _, err := io.WriteString(client, answer); err != nil {
					return
				}
				continue
			}
			if replica && commandName(buf[:n]) == "get" {
				f.stale.Add(1)
			}
			if replica && (strings.Contains(sent, "eval") || commandName(buf[:n]) == "set") {
				f.refused.Add(1)
				for start := time.Now(); f.refused.Load() < f.atOnce.Load() && time.Since(start) < time.Second; {
					time.Sleep(time.Millisecond)
				}
				if _, err := io.WriteString(client, "-READONLY You can't write against a read only replica.\r\n"); err != nil {
					return
				}
				continue
			}
			if w := f.word.Load(); w != nil && strings.Contains(sent, *w) && f.word.CompareAndSwap(w, nil) {
				if f.unsent.Load() {
					f.lost.Add(1)
					client.Close()
					return
				}
				cut.Store(true)
			}
			if _, err := io.WriteString(server, sent); err != nil {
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
		if cut.Load() {
			f.lost.Add(1)
			return
		}
		if _, err := client.Write(buf[:n]); err != nil {
			return
		}
	}
}

// role is what a replica says about itself. "" leaves the answer to the real Redis.
func (f *faultyRedis) role(command string, replica bool) string {
	if command == "role" && f.noRole.Load() || command == "info" && f.noInfo.Load() {
		return "-NOPERM User default has no permissions to run the '" + command + "' command\r\n"
	}
	link, status := "connect", "down"
	if p := f.link.Load(); p != nil {
		link = *p
	}
	if link == "connected" {
		status = "up"
	}
	switch {
	case replica && command == "role":
		return fmt.Sprintf("*5\r\n$5\r\nslave\r\n$6\r\nmaster\r\n:6379\r\n$%d\r\n%s\r\n:0\r\n", len(link), link)
	case replica && command == "info":
		text := "# Replication\r\nrole:slave\r\nmaster_host:master\r\nmaster_link_status:" + status + "\r\n"
		return fmt.Sprintf("$%d\r\n%s\r\n", len(text), text)
	}
	return ""
}

// openConnections leaves n idle connections in the client's pool.
func (f *faultyRedis) openConnections(t *testing.T, n int) {
	t.Helper()
	conns := make([]*redis.Conn, n)
	for i := range conns {
		conns[i] = f.Redis().(*redis.Client).Conn()
		if err := conns[i].Ping(context.Background()).Err(); err != nil {
			t.Fatal(err)
		}
	}
	for _, conn := range conns {
		conn.Close()
	}
}

// A give-back whose connection ended is sent again, and taken out once: when Redis
// had run it, and when Redis never got it.
func TestGiveBackCountsOnceAfterAFault(t *testing.T) {
	ctx := context.Background()
	for name, fault := range map[string]func(*faultyRedis, string){
		"the answer is lost": (*faultyRedis).lose, "the command is lost": (*faultyRedis).reset,
	} {
		t.Run(name+", the calls a minute of a tool", func(t *testing.T) {
			c := newFaultyRedis(t)
			s, key := NewToolCallBudgetStore(c.Client), c.prefix+"{org}:minute"
			count := func() []ToolCallLimit {
				limits := []ToolCallLimit{{Key: key, Limit: 9}}
				if index, _, err := s.Rate(ctx, limits); err != nil || index != -1 {
					t.Fatal(index, err)
				}
				return limits
			}
			// The first one brings the script to Redis.
			if err := s.GiveBack(ctx, count()); err != nil {
				t.Fatal(err)
			}
			count()
			count()
			last := count()
			fault(c, "evalsha")
			if err := s.GiveBack(ctx, last); err != nil {
				t.Error(err)
			}
			if n, _ := c.Redis().Get(ctx, key).Int(); n != 2 || c.lost.Load() != 1 {
				t.Fatalf("%d calls counted after one of 3 was given back and %d faults, want 2 and 1", n, c.lost.Load())
			}
		})
		t.Run(name+", the minute of a limit", func(t *testing.T) {
			c := newFaultyRedis(t)
			rl := NewRateLimiter(c.Client, nil, c.prefix)
			var d LimitDecision
			for range 6 {
				if d = rl.AllowN([]LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}}); !d.Allowed || d.Local {
					t.Fatalf("%+v", d)
				}
			}
			rl.Settle([]string{"org:a:rpm"}, d, -1)
			for range 3 { // three in a row open the breaker for a command that counts there
				fault(c, "evalsha")
				rl.Settle([]string{"org:a:rpm"}, d, -1)
			}
			if n := rl.r7Count(t, "org:a:rpm", d.Window); n != 2 || c.lost.Load() != 3 {
				t.Fatalf("%d requests counted after 4 of 6 were given back and %d faults, want 2 and 3", n, c.lost.Load())
			}
			markers, err := c.Redis().Keys(ctx, c.prefix+"*:back:*").Result()
			if err != nil || len(markers) != 4 {
				t.Fatalf("markers %v (%v), want one for each of the 4 give-backs", markers, err)
			}
			for _, marker := range markers {
				if left := c.Redis().PTTL(ctx, marker).Val(); left <= 0 || left > time.Minute {
					t.Errorf("a marker stays for %v, want at most a minute", left)
				}
			}
		})
	}
}

// Every caller's limits, credits and key checks share one circuit breaker. A
// give-back leaves it as it was, whatever it meets.
func TestAGiveBackIsNoOutage(t *testing.T) {
	setup := func(t *testing.T) (*faultyRedis, *RateLimiter, LimitDecision) {
		c := newFaultyRedis(t)
		rl := NewRateLimiter(c.Client, nil, c.prefix)
		var d LimitDecision
		for range 5 {
			if d = rl.AllowN([]LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}}); !d.Allowed || d.Local {
				t.Fatalf("%+v", d)
			}
		}
		return c, rl, d
	}
	t.Run("connections to a read-only replica", func(t *testing.T) {
		c, rl, d := setup(t)
		c.openConnections(t, 3)
		c.failover()
		c.atOnce.Store(3) // all three connections are in use when the first one is refused
		var all sync.WaitGroup
		for range 3 {
			all.Go(func() { rl.Settle([]string{"org:a:rpm"}, d, -1) })
		}
		all.Wait()
		if n := c.refused.Load(); n < 3 {
			t.Fatalf("the replica refused %d commands, want at least 3", n)
		}
		if n := rl.r7Count(t, "org:a:rpm", d.Window); n != 2 {
			t.Errorf("%d requests counted after 3 of 5 were given back, want 2", n)
		}
		if other := rl.AllowN([]LimitCheck{{Key: "org:b:rpm", Limit: 9, Cost: 1}}); !c.Available() || !other.Allowed || other.Local {
			t.Errorf("another organization's request: %+v, want it counted in Redis", other)
		}
	})
	t.Run("a failure and a success are not counted", func(t *testing.T) {
		c, _, _ := setup(t)
		for range 3 {
			if err := c.DoAside(func(redis.UniversalClient) error { return io.EOF }); !errors.Is(err, io.EOF) {
				t.Fatal(err)
			}
		}
		if !c.Available() {
			t.Fatal("three failures aside opened the breaker")
		}
		c.breaker.record(io.EOF)
		c.breaker.record(io.EOF)
		if err := c.DoAside(func(redis.UniversalClient) error { return nil }); err != nil {
			t.Fatal(err)
		}
		c.breaker.record(io.EOF)
		if c.Available() {
			t.Fatal("a success aside between three failures kept the breaker closed")
		}
	})
	t.Run("nothing is sent while the breaker is open", func(t *testing.T) {
		c, rl, d := setup(t)
		c.breaker.openNow()
		err := c.DoAside(func(redis.UniversalClient) error { t.Error("sent"); return nil })
		if !errors.Is(err, ErrCircuitOpen) {
			t.Errorf("error %v, want ErrCircuitOpen", err)
		}
		rl.Settle([]string{"org:a:rpm"}, d, -1)
		if n := rl.r7Count(t, "org:a:rpm", d.Window); n != 5 {
			t.Errorf("%d requests counted, want all 5", n)
		}
	})
}

// The copy that a gateway keeps for itself has minutes of its own.
func TestSettleGivesTheLocalCopyItsOwnWindow(t *testing.T) {
	c, prefix := r7Client(t)
	local := &r7Local{}
	rl := NewRateLimiter(c, local, prefix)
	key, check := []string{"org:a:rpm"}, func() []LimitCheck { return []LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}} }
	d := rl.AllowN(check())
	rl.Settle(key, d, -1)
	if local.settle != 1 || local.lastDecision.Window != 42 || !local.lastDecision.Local {
		t.Fatalf("the copy was given %+v, want its own decision with window 42", local.lastDecision)
	}
	// A request that the copy had no room for is not in it.
	local.refuse = true
	d = rl.AllowN(check())
	rl.Settle(key, d, -1)
	if local.settle != 1 {
		t.Fatal("the copy gave back a request it never counted")
	}
	rl.Settle(key, d, 5)
	if local.settle != 2 || local.lastDelta != 5 {
		t.Fatal("the copy did not get what the request used")
	}
}
