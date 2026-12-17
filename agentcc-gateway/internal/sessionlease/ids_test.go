package sessionlease

import (
	"context"
	"errors"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestMintedIDVerifiesInOneSpellingOnly(t *testing.T) {
	key := fixtureIDKey()
	issued := time.UnixMilli(1_800_000_000_123)
	id, err := mintID(key, issued)
	if err != nil {
		t.Fatal(err)
	}
	if !regexp.MustCompile(`^sl2\.[1-9][0-9]*\.[0-9a-f]{32}\.[0-9a-f]{64}$`).MatchString(id) || !bounded(id) {
		t.Fatalf("minted id shape: %q", id)
	}
	if got, err := verifyID(key, id); err != nil || !got.Equal(issued) {
		t.Fatalf("verify minted id: %v %v", got, err)
	}
	other, err := mintID(key, issued)
	if err != nil || other == id {
		t.Fatalf("two mints share an id: %v", err)
	}
	parts := strings.Split(id, ".")
	otherKey := append([]byte(nil), key...)
	otherKey[0] ^= 1
	for name, bad := range map[string]string{
		"caller chosen":       "synthetic-id",
		"uppercase mac":       parts[0] + "." + parts[1] + "." + parts[2] + "." + strings.ToUpper(parts[3]),
		"uppercase nonce":     parts[0] + "." + parts[1] + "." + strings.ToUpper(parts[2]) + "." + parts[3],
		"leading zero issued": parts[0] + ".0" + parts[1] + "." + parts[2] + "." + parts[3],
		"plus-signed issued":  parts[0] + ".+" + parts[1] + "." + parts[2] + "." + parts[3],
		"later issue time":    parts[0] + "." + strconv.FormatInt(issued.UnixMilli()+1, 10) + "." + parts[2] + "." + parts[3],
		"other version":       "sl1." + parts[1] + "." + parts[2] + "." + parts[3],
		"extra part":          id + ".x",
		"trailing space":      id + " ",
	} {
		if _, err := verifyID(key, bad); err != ErrBinding {
			t.Fatalf("%s: %q verified: %v", name, bad, err)
		}
	}
	if _, err := verifyID(otherKey, id); err != ErrBinding {
		t.Fatalf("id verified under another key: %v", err)
	}
	if _, err := mintID(key[:MinIDKeyBytes-1], issued); err == nil {
		t.Fatal("short key minted an id")
	}
	if _, err := New(nil, fixturePolicy(), key[:MinIDKeyBytes-1]); err != ErrBinding {
		t.Fatalf("short id key accepted: %v", err)
	}
}

// The horizon must end before Redis can expire the last key an id wrote, by
// a margin wider than the clock skew tolerated between replicas.
func TestIDHorizonEndsBeforeRetention(t *testing.T) {
	want := "local RETENTION_MS = " + strconv.FormatInt(retention.Milliseconds(), 10) + "\n"
	for name, script := range map[string]string{"directory.lua": directoryScript, "lease.lua": leaseScript} {
		if !strings.Contains(script, want) {
			t.Fatalf("%s retention is not %v", name, retention)
		}
	}
	if IDHorizon+3*idFutureSkew >= retention {
		t.Fatalf("horizon %v leaves no skew margin before retention %v", IDHorizon, retention)
	}
}

func idStore(t *testing.T, calls *int) (*Store, *time.Time) {
	t.Helper()
	clock := time.Now()
	return &Store{policy: fixturePolicy(), idKey: fixtureIDKey(), now: func() time.Time { return clock }, eval: func(context.Context, string, []string, ...any) (any, error) {
		*calls++
		return nil, errors.New("synthetic-redis-unavailable")
	}}, &clock
}

// Acquire refuses an id it did not mint, or one past the horizon, before any
// Redis call: no key is read or written for it.
func TestAcquireRefusesForeignAndExpiredIDsWithoutRedis(t *testing.T) {
	calls := 0
	s, clock := idStore(t, &calls)
	issued := *clock
	id, err := s.MintID()
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if _, err := s.Acquire(ctx, fixtureRequest("synthetic-id")); err != ErrBinding {
		t.Fatalf("caller-chosen id: %v", err)
	}
	*clock = issued.Add(IDHorizon)
	if _, err := s.Acquire(ctx, fixtureRequest(id)); err != ErrGone {
		t.Fatalf("id at the horizon: %v", err)
	}
	*clock = issued.Add(retention + time.Hour)
	if _, err := s.Acquire(ctx, fixtureRequest(id)); err != ErrGone {
		t.Fatalf("id past retention: %v", err)
	}
	*clock = issued.Add(-idFutureSkew - time.Millisecond)
	if _, err := s.Acquire(ctx, fixtureRequest(id)); err != ErrClock {
		t.Fatalf("id issued ahead of this clock: %v", err)
	}
	if err := s.Release(ctx, fixtureRequest("synthetic-id").Binding); err != ErrBinding {
		t.Fatalf("release of a caller-chosen id: %v", err)
	}
	if _, err := s.Renew(ctx, fixtureRequest("synthetic-id").Binding, true); err != ErrBinding {
		t.Fatalf("renew of a caller-chosen id: %v", err)
	}
	if calls != 0 {
		t.Fatalf("refused ids reached Redis %d times", calls)
	}

	// Inside the horizon the id goes to Redis.
	*clock = issued.Add(IDHorizon - time.Millisecond)
	if _, err := s.Acquire(ctx, fixtureRequest(id)); err != ErrUnavailable || calls != 1 {
		t.Fatalf("id inside the horizon: %v after %d calls", err, calls)
	}
}

// A lease acquired just inside the horizon still renews and releases after
// it: the horizon bounds only the first acquire.
func TestRenewAndReleaseAreNotBoundByTheHorizon(t *testing.T) {
	calls := 0
	s, clock := idStore(t, &calls)
	id, err := s.MintID()
	if err != nil {
		t.Fatal(err)
	}
	*clock = clock.Add(retention + time.Hour)
	b := fixtureRequest(id).Binding
	if _, err := s.Renew(context.Background(), b, true); err != ErrUnavailable {
		t.Fatalf("renew: %v", err)
	}
	if err := s.Release(context.Background(), b); err != ErrUnavailable {
		t.Fatalf("release: %v", err)
	}
	if calls != 2 {
		t.Fatalf("renew and release reached Redis %d times, want 2", calls)
	}
}
