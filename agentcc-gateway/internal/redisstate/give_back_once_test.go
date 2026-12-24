package redisstate

import (
	"context"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// answerLostRedis is a client whose next command with word runs in Redis, and
// whose connection then ends before the answer. The client's own way with that is
// to send the command again. lost counts how often it happened.
func answerLostRedis(t *testing.T) (c *Client, prefix string, lose func(word string), lost *atomic.Int32) {
	t.Helper()
	_, prefix = r7Client(t)
	addr := os.Getenv("TEST_REDIS_ADDR")
	var word atomic.Pointer[string]
	lost = new(atomic.Int32)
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
			go func() {
				defer client.Close()
				server, err := net.Dial("tcp", addr)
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
						if w := word.Load(); w != nil && strings.Contains(string(buf[:n]), *w) && word.CompareAndSwap(w, nil) {
							cut.Store(true)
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
					if cut.Load() {
						lost.Add(1)
						return
					}
					if _, err := io.WriteString(client, string(buf[:n])); err != nil {
						return
					}
				}
			}()
		}
	}()
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	c, err = NewClient(Config{Address: ln.Addr().String(), DB: db, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { c.Close() })
	return c, prefix, func(w string) { word.Store(&w) }, lost
}

// What is given back twice lets a request through that the limit does not allow.
func TestGiveBackIsSentOnce(t *testing.T) {
	ctx := context.Background()
	t.Run("the calls a minute of a tool", func(t *testing.T) {
		c, prefix, lose, lost := answerLostRedis(t)
		s, key := NewToolCallBudgetStore(c), prefix+"{org}:minute"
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
		lose("evalsha")
		_ = s.GiveBack(ctx, last)
		if n, _ := c.Redis().Get(ctx, key).Int(); n != 2 || lost.Load() != 1 {
			t.Fatalf("%d calls counted after one of 3 was given back and %d answers were lost, want 2 and 1", n, lost.Load())
		}
	})
	t.Run("the minute of a limit", func(t *testing.T) {
		c, prefix, lose, lost := answerLostRedis(t)
		rl := NewRateLimiter(c, &r7Local{}, prefix)
		var d LimitDecision
		for range 4 {
			if d = rl.AllowN([]LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}}); !d.Allowed || d.Local {
				t.Fatalf("%+v", d)
			}
		}
		rl.Settle([]string{"org:a:rpm"}, d, -1)
		lose("evalsha")
		rl.Settle([]string{"org:a:rpm"}, d, -1)
		if n := rl.r7Count(t, "org:a:rpm", d.Window); n != 2 || lost.Load() != 1 {
			t.Fatalf("%d requests counted after 2 of 4 were given back and %d answers were lost, want 2 and 1", n, lost.Load())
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
