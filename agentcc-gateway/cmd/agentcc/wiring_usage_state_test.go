package main

import (
	"context"
	"fmt"
	"net"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	platformMark = "0123456789abcdef0123456789abcdef"
	otherMark    = "fedcba9876543210fedcba9876543210"
)

// usageStateGateway is the watch of a gateway that keeps its own state in
// database 1, with redis.quota_url at quotaURL.
func usageStateGateway(t *testing.T, address, quotaURL string) *usageStateWatch {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Redis.Address, cfg.Redis.Password, cfg.Redis.DB, cfg.Redis.QuotaURL = address, quotaTestPassword, 1, quotaURL
	shared, err := redisstate.NewClient(redisstate.Config{Address: address, Password: quotaTestPassword, DB: 1})
	if err != nil {
		t.Fatal(err)
	}
	quota, err := newQuotaPlugin(cfg, shared)
	if err != nil {
		t.Fatal(err)
	}
	return newUsageStateWatch(quota)
}

// lines is how often the log names the setting, while each of times is a load.
func lines(t *testing.T, watch *usageStateWatch, mark string, times ...time.Time) int {
	t.Helper()
	var log string
	watch.warn = func(msg string, args ...any) { log += fmt.Sprintln(append([]any{msg}, args...)...) }
	for _, now := range times {
		watch.now = func() time.Time { return now }
		watch.look(context.Background(), mark)
	}
	for _, secret := range []string{quotaTestPassword, "127.0.0.1", "redis://", platformMark, otherMark} {
		if strings.Contains(log, secret) {
			t.Errorf("the log carries %q:\n%s", secret, log)
		}
	}
	return strings.Count(log, "set AGENTCC_QUOTA_REDIS_URL to")
}

func TestTheGatewaySaysOnceADayThatItDoesNotReadTheUsagePauses(t *testing.T) {
	address := startTestRedis(t, map[int]map[string]string{0: {usageStateMarkKey: platformMark}, 1: {}, 2: {usageStateMarkKey: otherMark}})
	start := time.Date(2026, 12, 26, 1, 0, 0, 0, time.UTC)
	loads := []time.Time{start, start.Add(time.Minute), start.Add(23 * time.Hour), start.Add(24 * time.Hour), start.Add(25 * time.Hour)}
	for name, tc := range map[string]struct {
		watch   *usageStateWatch
		missing bool
	}{
		"no setting, and the platform in another database":        {usageStateGateway(t, address, ""), true},
		"the setting names the platform's database":               {usageStateGateway(t, address, quotaURL(address, 0)), false},
		"the setting names the database of another platform":      {usageStateGateway(t, address, quotaURL(address, 2)), true},
		"a gateway without Redis, which reads no pauses anywhere": {newUsageStateWatch(nil), true},
	} {
		want := 0
		if tc.missing {
			want = 2
		}
		if n := lines(t, tc.watch, platformMark, loads...); n != want || tc.watch.missing.Load() != tc.missing {
			t.Errorf("%s: said %d times, on /readyz %v, want %d times and %v", name, n, tc.watch.missing.Load(), want, tc.missing)
		}
	}
}

func TestTheGatewayStopsSayingItWhenThePausesAreFound(t *testing.T) {
	address := startTestRedis(t, map[int]map[string]string{1: {usageStateMarkKey: platformMark}})
	watch := usageStateGateway(t, address, "")
	now := time.Now()
	for _, step := range []struct {
		mark string
		said int
	}{{otherMark, 1}, {platformMark, 0}, {otherMark, 1}} {
		n := lines(t, watch, step.mark, now, now)
		if missing := step.said == 1; n != step.said || watch.missing.Load() != missing {
			t.Errorf("mark %s: said %d times, on /readyz %v", step.mark, n, watch.missing.Load())
		}
	}
}

func TestTheGatewaySaysNothingAboutPausesThatItKnowsNothingOf(t *testing.T) {
	address := startTestRedis(t, map[int]map[string]string{0: {}, 1: {}})
	closed, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	_ = closed.Close()
	for name, tc := range map[string]struct{ quotaURL, mark string }{
		"a platform that sends no mark":     {"", ""},
		"something that is not a mark":      {"", "db=0"},
		"a Redis that does not answer":      {quotaURL(closed.Addr().String(), 0), platformMark},
		"a Redis that refuses the password": {"redis://:wrong@" + address + "/0", platformMark},
	} {
		watch := usageStateGateway(t, address, tc.quotaURL)
		if n := lines(t, watch, tc.mark, time.Now()); n != 0 || watch.missing.Load() {
			t.Errorf("%s: said %d times, on /readyz %v", name, n, watch.missing.Load())
		}
	}
}
