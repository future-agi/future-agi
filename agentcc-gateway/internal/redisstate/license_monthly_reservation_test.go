package redisstate

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func testLicenseStore(t *testing.T) (*LicenseStore, *Client, string) {
	t.Helper()
	if os.Getenv("TEST_REDIS_ADDR") == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := NewClient(Config{Address: redisAddr(), DB: db, Timeout: time.Second})
	if err != nil {
		t.Skipf("skipping: Redis not available at %s: %v", redisAddr(), err)
	}
	licenseID := fmt.Sprintf("lic_resv_%s_%d", t.Name(), time.Now().UnixNano())
	month := time.Now().UTC().Format("2006-01")
	t.Cleanup(func() {
		ctx := context.Background()
		rdb := client.Redis()
		rdb.Del(ctx,
			"license_usage:"+licenseID+":"+month,
			"license_usage_resv:"+licenseID+":"+month,
		)
		client.Close()
	})
	return NewLicenseStore(client), client, licenseID
}

func TestMonthlyUsageReservationConcurrentCap(t *testing.T) {
	store, _, licenseID := testLicenseStore(t)

	const (
		limit      = 2
		goroutines = 10
	)
	var admitted atomic.Int32
	resvs := make([]*MonthlyUsageReservation, goroutines)
	var wg sync.WaitGroup
	start := make(chan struct{})

	for i := 0; i < goroutines; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			resv, ok, err := store.ReserveMonthlyUsage(licenseID, limit, time.Minute)
			if err != nil {
				t.Errorf("ReserveMonthlyUsage error: %v", err)
				return
			}
			if ok {
				admitted.Add(1)
				resvs[idx] = resv
			}
		}(i)
	}
	close(start)
	wg.Wait()

	if got := admitted.Load(); got != limit {
		t.Fatalf("concurrent reservations admitted %d, want exactly %d", got, limit)
	}

	var firstResv *MonthlyUsageReservation
	for _, r := range resvs {
		if r != nil {
			firstResv = r
			break
		}
	}
	if err := store.ReleaseMonthlyUsage(firstResv); err != nil {
		t.Fatalf("ReleaseMonthlyUsage failed: %v", err)
	}

	replacement, ok, err := store.ReserveMonthlyUsage(licenseID, limit, time.Minute)
	if err != nil || !ok || replacement == nil {
		t.Fatalf("expected capacity after release, got ok=%v err=%v", ok, err)
	}

	if err := store.SettleMonthlyUsage(replacement); err != nil {
		t.Fatalf("SettleMonthlyUsage failed: %v", err)
	}
	if _, ok, err := store.ReserveMonthlyUsage(licenseID, limit, time.Minute); err != nil || ok {
		t.Fatalf("expected cap still full after settle, got ok=%v err=%v", ok, err)
	}
}

func TestMonthlyUsageReservationReclaimsAbandoned(t *testing.T) {
	store, _, licenseID := testLicenseStore(t)

	resv, ok, err := store.ReserveMonthlyUsage(licenseID, 1, 25*time.Millisecond)
	if err != nil || !ok || resv == nil {
		t.Fatalf("initial reservation failed: ok=%v err=%v", ok, err)
	}
	if _, ok, err := store.ReserveMonthlyUsage(licenseID, 1, time.Minute); err != nil || ok {
		t.Fatalf("expected active reservation to block second caller: ok=%v err=%v", ok, err)
	}

	time.Sleep(40 * time.Millisecond)

	resv2, ok, err := store.ReserveMonthlyUsage(licenseID, 1, time.Minute)
	if err != nil || !ok || resv2 == nil {
		t.Fatalf("expected expired reservation to be reclaimed: ok=%v err=%v", ok, err)
	}
}

// A settlement whose connection ended is sent again, and counts once: when Redis had run
// it, and when Redis never got it. The next call counts too.
func TestLicenseCallCountsOnceAfterAFault(t *testing.T) {
	for name, fault := range map[string]func(*faultyRedis, string){
		"the answer is lost": (*faultyRedis).lose, "the command is lost": (*faultyRedis).reset,
	} {
		t.Run(name, func(t *testing.T) {
			_, direct, licenseID := testLicenseStore(t)
			c, ctx := newFaultyRedis(t), context.Background()
			store := NewLicenseStore(c.Client)
			reserve := func() *MonthlyUsageReservation {
				resv, ok, err := store.ReserveMonthlyUsage(licenseID, 9, time.Minute)
				if err != nil || !ok {
					t.Fatal(ok, err)
				}
				return resv
			}
			first, second := reserve(), reserve()
			// The first one brings the script to Redis.
			if err := store.SettleMonthlyUsage(first); err != nil {
				t.Fatal(err)
			}
			fault(c, "evalsha")
			if err := store.SettleMonthlyUsage(second); err != nil {
				t.Fatal(err)
			}
			usage := "license_usage:" + licenseID + ":" + second.Month
			if n, _ := direct.Redis().Get(ctx, usage).Int(); n != 2 || c.lost.Load() != 1 {
				t.Fatalf("2 calls counted as %d with %d faults, want 2 and 1", n, c.lost.Load())
			}
			if n := direct.Redis().ZCard(ctx, "license_usage_resv:"+licenseID+":"+second.Month).Val(); n != 0 {
				t.Errorf("%d reservations left, want none", n)
			}
			for _, resv := range []*MonthlyUsageReservation{first, second} {
				marker := "license_usage_sent:{" + usage + "}:" + resv.Token
				if left := direct.Redis().TTL(ctx, marker).Val(); left <= time.Minute || left > 2*time.Minute {
					t.Errorf("the marker of a call stays for %v, want between one and two minutes", left)
				}
				direct.Redis().Del(ctx, marker)
			}
		})
	}
}

// The reservation of a long call can be gone when the call ends. The call still counts.
func TestLicenseCallLongerThanItsHoldCounts(t *testing.T) {
	store, client, licenseID := testLicenseStore(t)
	resv, ok, err := store.ReserveMonthlyUsage(licenseID, 1, time.Millisecond)
	if err != nil || !ok {
		t.Fatal(ok, err)
	}
	time.Sleep(5 * time.Millisecond)
	next, ok, err := store.ReserveMonthlyUsage(licenseID, 1, time.Minute) // drops the hold that ended
	if err != nil || !ok {
		t.Fatal(ok, err)
	}
	if err := store.SettleMonthlyUsage(resv); err != nil {
		t.Fatal(err)
	}
	usage := "license_usage:" + licenseID + ":" + resv.Month
	t.Cleanup(func() {
		client.Redis().Del(context.Background(), "license_usage_sent:{"+usage+"}:"+resv.Token)
	})
	if n, _ := client.Redis().Get(context.Background(), usage).Int(); n != 1 {
		t.Fatalf("a call that outlived its hold counted as %d, want 1", n)
	}
	if n := client.Redis().ZCard(context.Background(), "license_usage_resv:"+licenseID+":"+next.Month).Val(); n != 1 {
		t.Fatalf("%d reservations, want the one of the next call", n)
	}
}
