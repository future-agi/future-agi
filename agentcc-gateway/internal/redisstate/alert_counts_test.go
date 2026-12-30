package redisstate

import (
	"strings"
	"testing"
	"time"
)

const alertTestInterval = 100 * time.Millisecond

func alertReport(attempt int64) AlertReport {
	return AlertReport{
		Org: "org-a", Rule: "none", Counted: "request_count", Condition: "<", Threshold: 1,
		Window: time.Second, Cooldown: time.Hour, Counting: time.Hour, Attempt: attempt, Check: true,
	}
}

// untilDue reports r every interval, as gateways do, until it is due.
func untilDue(t *testing.T, c *AlertCounts, r AlertReport) AlertReport {
	t.Helper()
	for started := time.Now(); time.Since(started) < 10*time.Second; time.Sleep(c.interval) {
		_, due, err := c.Report(bg, r)
		if err != nil {
			t.Fatal(err)
		}
		if due {
			return r
		}
		r.Attempt++
	}
	t.Fatal("the rule never came true")
	return r
}

func dueNow(t *testing.T, c *AlertCounts, r AlertReport) bool {
	t.Helper()
	_, due, err := c.Report(bg, r)
	if err != nil {
		t.Fatal(err)
	}
	return due
}

// The answer to a report can be lost after Redis recorded the firing.
func TestAlertCountsGiveALostFiringAgainToTheSameAttempt(t *testing.T) {
	store, _, prefix := spendGuardTestStore(t)
	a := NewAlertCounts(store.client, prefix, alertTestInterval)
	b := NewAlertCounts(store.client, prefix, alertTestInterval)
	fired := untilDue(t, a, alertReport(0))
	if dueNow(t, b, alertReport(fired.Attempt)) {
		t.Fatal("another gateway may fire the rule inside its cooldown")
	}
	if !dueNow(t, a, fired) {
		t.Fatal("the attempt whose answer was lost does not get its firing again")
	}
	next := fired
	next.Attempt++
	if dueNow(t, a, next) {
		t.Fatal("the next attempt fires the rule inside its cooldown")
	}
}

func TestAlertCountsReleaseMakesTheRuleDueAgain(t *testing.T) {
	store, _, prefix := spendGuardTestStore(t)
	a := NewAlertCounts(store.client, prefix, alertTestInterval)
	b := NewAlertCounts(store.client, prefix, alertTestInterval)
	fired := untilDue(t, a, alertReport(0))
	if err := b.Release(bg, fired); err != nil {
		t.Fatal(err)
	}
	if dueNow(t, b, alertReport(0)) {
		t.Fatal("a gateway took back the firing of another one")
	}
	if err := a.Release(bg, fired); err != nil {
		t.Fatal(err)
	}
	if !dueNow(t, b, alertReport(1)) {
		t.Fatal("the rule is not due after its firing was taken back")
	}
}

func TestAlertCountsKeysExpireAndShareASlot(t *testing.T) {
	store, rdb, prefix := spendGuardTestStore(t)
	a := NewAlertCounts(store.client, prefix, alertTestInterval)
	for _, org := range []string{"", "org-a"} {
		r := alertReport(0)
		r.Org = org
		r = untilDue(t, a, r)
		tag := "{operator}"
		if org != "" {
			tag = "{" + org + "}"
		}
		for _, key := range a.keys(r) {
			if ttl := rdb.PTTL(bg, key).Val(); ttl <= 0 {
				t.Errorf("%s has no expiry (%v)", key, ttl)
			}
			if !strings.Contains(strings.TrimPrefix(key, prefix), tag) {
				t.Errorf("%s has no hash tag %s", key, tag)
			}
		}
	}
}
