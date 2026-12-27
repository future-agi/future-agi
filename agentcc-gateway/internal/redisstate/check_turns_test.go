package redisstate

import (
	"context"
	"errors"
	"testing"
	"testing/synctest"
	"time"
)

func TestAsManyChecksHaveATurnAsThereAreConnections(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		turns := NewCheckTurns(2)
		first, _ := turns.Take(t.Context())
		second, _ := turns.Take(t.Context())
		waited := make(chan time.Duration)
		start := time.Now()
		go func() {
			done, err := turns.Take(t.Context())
			if err != nil {
				t.Errorf("the third check got no turn: %v", err)
			} else {
				defer done()
			}
			waited <- time.Since(start)
		}()
		time.Sleep(3 * time.Second)
		first()
		if got := <-waited; got != 3*time.Second {
			t.Errorf("the third check waited %s, want until the first one ended", got)
		}
		second()
		synctest.Wait()
		if n := len(turns.places); n != 0 {
			t.Errorf("%d turns were not given back", n)
		}
	})
}

func TestTheWaitForATurnEnds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		turns := NewCheckTurns(1)
		done, _ := turns.Take(t.Context())
		short, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		for _, tc := range []struct {
			name string
			ctx  context.Context
			want time.Duration
			err  error
		}{
			{"with the call", short, time.Second, context.DeadlineExceeded},
			{"by itself", t.Context(), checkTurnWait, errNoCheckTurn},
		} {
			start := time.Now()
			if _, err := turns.Take(tc.ctx); !errors.Is(err, tc.err) || time.Since(start) != tc.want {
				t.Errorf("%s: %v after %s, want %v after %s", tc.name, err, time.Since(start), tc.err, tc.want)
			}
		}
		// A free turn is taken at once: what a call whose time is over gets is decided elsewhere.
		done()
		if done, err := turns.Take(short); err != nil {
			t.Errorf("a free turn was refused: %v", err)
		} else {
			done()
		}
	})
}

// Every client on one pool shares the turns, also one that starts during an outage.
func TestCheckTurnsBelongToThePool(t *testing.T) {
	client, _, err := NewResilientClient(Config{Address: "127.0.0.1:1", PoolSize: 3, Timeout: 50 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	turns := client.CheckTurns()
	if turns == nil || cap(turns.places) != 3 {
		t.Fatalf("a pool of 3 connections has the turns %v", turns)
	}
	if client.WithOwnBreaker().CheckTurns() != turns {
		t.Error("a client on the same pool has turns of its own")
	}
	var none *Client
	if done, err := none.CheckTurns().Take(t.Context()); err != nil {
		t.Errorf("without Redis: %v", err)
	} else {
		done()
	}
}
