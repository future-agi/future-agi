package redisstate

import (
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

const oneHash, otherHash = "1111111111111111111111111111111111111111111111111111111111111111", "2222222222222222222222222222222222222222222222222222222222222222"

// twoGateways are two broadcasters on one Redis, each of its own client, that have asked
// it what it is.
func twoGateways(t *testing.T) (s *toldRedis, one, other *KeyRevocationBroadcaster) {
	t.Helper()
	s = newToldRedis(t)
	a, b := s.client(t), s.client(t)
	learned(t, s, a)
	learned(t, s, b)
	return s, NewKeyRevocationBroadcaster(a), NewKeyRevocationBroadcaster(b)
}

// A change of a key that is made while Redis is away reaches the other gateway with the
// first call that it serves again.
func TestAKeyChangeFromAnOutageIsThereFirst(t *testing.T) {
	const minted = "key_0123456789abcdef01234567"
	for name, tc := range map[string]struct {
		change   func(*KeyRevocationBroadcaster) error
		id, hash string // that the other gateway asks for
		message  string
	}{
		"a key": {func(b *KeyRevocationBroadcaster) error { return b.PublishCredentialWithError(bg, "k", oneHash) }, "k", oneHash, "sha256:" + oneHash},
		"a key that ends later": {func(b *KeyRevocationBroadcaster) error {
			return b.PublishCredentialUntil(bg, "k", oneHash, time.Now().Add(time.Hour))
		}, "k", oneHash, "sha256:" + oneHash},
		"the secret before a rotation": {func(b *KeyRevocationBroadcaster) error {
			return errors.Join(b.PublishCredentialWithError(bg, "k", otherHash), b.PublishCredentialWithError(bg, "k", oneHash))
		}, "k", oneHash, "sha256:" + oneHash},
		"a rotation without grace": {func(b *KeyRevocationBroadcaster) error { b.EndSecret(oneHash); return io.EOF }, "k", oneHash, ""},
		"a key that is not held":   {func(b *KeyRevocationBroadcaster) error { return b.TombstoneUnheldKeyID(bg, minted) }, minted, oneHash, minted},
		"a caller that has left": {func(b *KeyRevocationBroadcaster) error {
			return b.PublishCredentialWithError(goneCaller(), "k", oneHash)
		}, "k", oneHash, "sha256:" + oneHash},
		"while the breaker is shut": {nil, "k", oneHash, "sha256:" + oneHash},
	} {
		for _, silent := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/silent %t", name, silent), func(t *testing.T) {
				t.Parallel()
				s, one, other := twoGateways(t)
				s.away(!silent, silent)
				if tc.change != nil {
					opensBy(t, one.client, readNothing)
				}
				opensBy(t, other.client, readNothing)
				opened := time.Now()
				change := tc.change
				if change == nil {
					change = func(b *KeyRevocationBroadcaster) error { return b.PublishCredentialWithError(bg, "k", oneHash) }
				}
				if change(one) == nil {
					t.Fatal("the change is said to be passed on")
				}
				// The other gateway asks a moment after Redis is back.
				time.Sleep(time.Until(opened.Add(loneAskEvery - 10*time.Millisecond)))
				s.back()
				for start := time.Now(); ; time.Sleep(2 * time.Millisecond) {
					revoked, err := other.CheckCredentialRevocation(bg, tc.id, tc.hash)
					if err == nil && !revoked {
						t.Fatalf("the change was not there %v after Redis was back", time.Since(start))
					}
					if err == nil {
						break
					}
					if time.Since(start) > 3*time.Second {
						t.Fatal("no call is served")
					}
				}
				if sent := s.sentMessages(); tc.message == "" && len(sent) != 0 || tc.message != "" && !slices.Contains(sent, tc.message) {
					t.Errorf("sent %q, want %q", sent, tc.message)
				}
				if waiting := one.owed.left(nil); len(waiting) != 0 {
					time.Sleep(50 * time.Millisecond) // the last try tells it
					if waiting = one.owed.left(nil); len(waiting) != 0 {
						t.Errorf("still waiting: %v", waiting)
					}
				}
			})
		}
	}
}

// What is kept has its bounds: a number, and the time at which the key ends by itself.
// A server that refuses is asked less often, and a client that is closed asks no more.
func TestOwedKeyChangesAreBounded(t *testing.T) {
	s, one, _ := twoGateways(t)
	s.away(true, false)
	opensBy(t, one.client, readNothing)
	_ = one.PublishCredentialUntil(bg, "k", oneHash, time.Now().Add(300*time.Millisecond))
	_ = one.PublishCredentialWithError(bg, "k", otherHash)
	_ = one.PublishCredentialWithError(bg, "k", otherHash)
	if waiting := one.owed.left(nil); len(waiting) != 2 {
		t.Fatalf("%d changes wait, want 2", len(waiting))
	}
	time.Sleep(400 * time.Millisecond)
	if waiting := one.owed.left(nil); len(waiting) != 1 || waiting[0].member != otherHash {
		t.Fatalf("after the first key has ended: %v", waiting)
	}
	for i := range owedMost + 5 {
		one.owe(time.Time{}, owedChange{set: "s", member: fmt.Sprint(i)})
	}
	if waiting := one.owed.left(nil); len(waiting) != owedMost {
		t.Fatalf("%d changes wait, want %d", len(waiting), owedMost)
	}

	s, one, _ = twoGateways(t)
	refusal := "-READONLY You can't write against a read only replica.\r\n"
	s.refusal.Store(&refusal)
	if one.PublishCredentialWithError(bg, "k", oneHash) == nil {
		t.Fatal("the change is said to be passed on")
	}
	before := s.refusals.Load()
	time.Sleep(2500 * time.Millisecond)
	if tries := s.refusals.Load() - before; tries < 2 || tries > 4 {
		t.Errorf("%d tries in 2.5 seconds at a server that refuses", tries)
	}
	s.refusal.Store(nil)
	time.Sleep(1200 * time.Millisecond)
	if waiting := one.owed.left(nil); len(waiting) != 0 {
		t.Errorf("still waiting: %v", waiting)
	}

	// One that cannot take them now is no such server.
	for _, notNow := range []string{"-LOADING Redis is loading the dataset in memory\r\n", "-BUSY Redis is busy running a script.\r\n"} {
		s.refusal.Store(&notNow)
		if one.PublishCredentialWithError(bg, "k", oneHash) == nil {
			t.Fatal("the change is said to be passed on")
		}
		time.Sleep(300 * time.Millisecond)
		s.refusal.Store(nil)
		time.Sleep(200 * time.Millisecond)
		if waiting := one.owed.left(nil); len(waiting) != 0 {
			t.Errorf("still waiting after %q: %v", notNow, waiting)
		}
	}

	s.away(false, true)
	one.EndSecret(otherHash)
	time.Sleep(150 * time.Millisecond)
	start := time.Now()
	one.client.Close()
	if took := time.Since(start); took > 200*time.Millisecond {
		t.Errorf("Close took %v", took)
	}
	lost := s.lost.Load()
	time.Sleep(400 * time.Millisecond)
	if got := s.lost.Load() - lost; got != 0 {
		t.Errorf("%d commands after Close", got)
	}
}

// What cannot be passed on by its identity is not kept, and a gateway without Redis
// keeps nothing.
func TestWhatIsNotOwed(t *testing.T) {
	s, one, _ := twoGateways(t)
	s.away(true, false)
	opensBy(t, one.client, readNothing)
	_ = one.PublishWithError(bg, "cfg_1")
	_ = one.PublishCredentialWithError(bg, "cfg_1", "")
	_ = one.TombstoneUnheldKeyID(bg, "cfg_1")
	one.EndSecret("no hash")
	if waiting := one.owed.left(nil); len(waiting) != 0 {
		t.Errorf("kept %v", waiting)
	}
	for _, b := range []*KeyRevocationBroadcaster{nil, NewKeyRevocationBroadcaster(nil), NewKeyRevocationBroadcaster(&Client{rdb: redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"}), breaker: newCircuitBreaker(3, time.Minute)})} {
		b.EndSecret(oneHash)
		if err := b.PublishCredentialWithError(context.Background(), "k", oneHash); err == nil || !strings.Contains(err.Error(), "not broadcast") {
			t.Errorf("without Redis: %v", err)
		}
	}
}
