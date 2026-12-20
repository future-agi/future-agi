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
