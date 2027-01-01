package main

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const quotaTestPassword = "synthetic-quota-password"

// startTestRedis serves what the quota check and the spend guard read, over
// numbered databases, like the one Redis server that the platform backend and
// the gateway share under different numbers.
func startTestRedis(t *testing.T, databases map[int]map[string]string) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go serveTestRedis(conn, databases)
		}
	}()
	return listener.Addr().String()
}

func serveTestRedis(conn net.Conn, databases map[int]map[string]string) {
	defer conn.Close()
	in := bufio.NewReader(conn)
	signedIn, db := false, 0
	for {
		args, err := readTestCommand(in)
		if err != nil {
			return
		}
		reply := "-ERR unknown command\r\n"
		switch name := strings.ToLower(args[0]); {
		case name == "auth":
			reply = "-WRONGPASS invalid username-password pair\r\n"
			if signedIn = args[len(args)-1] == quotaTestPassword; signedIn {
				reply = "+OK\r\n"
			}
		case name == "hello" || name == "client":
		case !signedIn:
			reply = "-NOAUTH Authentication required.\r\n"
		case name == "select":
			db, _ = strconv.Atoi(args[1])
			reply = "+OK\r\n"
		case name == "ping":
			reply = "+PONG\r\n"
		case name == "get":
			reply = "$-1\r\n"
			if value, ok := databases[db][args[1]]; ok {
				reply = fmt.Sprintf("$%d\r\n%s\r\n", len(value), value)
			}
		case name == "sismember":
			reply = ":0\r\n"
		case name == "exists":
			reply = ":0\r\n"
			if _, ok := databases[db][args[1]]; ok {
				reply = ":1\r\n"
			}
		case name == "evalsha": // the spend guard's admission; its last argument says "paused"
			reply = "*1\r\n$2\r\nok\r\n"
			if args[len(args)-1] != "0" {
				reply = "*1\r\n$13\r\npaused_budget\r\n"
			}
		}
		if _, err := conn.Write([]byte(reply)); err != nil {
			return
		}
	}
}

func readTestCommand(in *bufio.Reader) ([]string, error) {
	number := func() (int, error) {
		line, err := in.ReadString('\n')
		if err != nil {
			return 0, err
		}
		return strconv.Atoi(strings.TrimSpace(line)[1:])
	}
	count, err := number()
	if err != nil {
		return nil, err
	}
	args := make([]string, count)
	for i := range args {
		size, err := number()
		if err != nil {
			return nil, err
		}
		raw := make([]byte, size+2)
		if _, err := io.ReadFull(in, raw); err != nil {
			return nil, err
		}
		args[i] = string(raw[:size])
	}
	return args, nil
}

// refusal is the error code the quota plugin gives a request of org-1.
func refusal(t *testing.T, cfg *config.Config, shared *redisstate.Client) string {
	t.Helper()
	plugin, err := newQuotaPlugin(cfg, shared)
	if err != nil || plugin == nil {
		t.Fatalf("newQuotaPlugin = %v, %v", plugin, err)
	}
	result := plugin.ProcessRequest(context.Background(), &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"},
	})
	if result.Error == nil {
		return ""
	}
	return result.Error.Code
}

// usageStateAnswers is what /readyz asks the quota plugin.
func usageStateAnswers(t *testing.T, cfg *config.Config) bool {
	t.Helper()
	plugin, err := newQuotaPlugin(cfg, nil)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	return plugin.Check(ctx) == nil
}

func quotaURL(address string, db int) string {
	return fmt.Sprintf("redis://:%s@%s/%d", quotaTestPassword, address, db)
}

// The backend writes to database 0 and the gateway keeps its own state in 4,
// as the Helm chart sets them.
func TestQuotaPluginSeesAPauseInTheBackendsDatabase(t *testing.T) {
	address := startTestRedis(t, map[int]map[string]string{
		0: {"pause:org-1:gateway_requests": time.Now().UTC().Format("2006-01")},
	})
	shared, err := redisstate.NewClient(redisstate.Config{Address: address, Password: quotaTestPassword, DB: 4})
	if err != nil {
		t.Fatal(err)
	}
	cfg := config.DefaultConfig()

	if code := refusal(t, cfg, shared); code != "" {
		t.Fatalf("without a quota URL the gateway reads its own database, got %q", code)
	}
	cfg.Redis.QuotaURL = quotaURL(address, 0)
	if code := refusal(t, cfg, shared); code != "usage_paused" {
		t.Fatalf("refusal = %q, want usage_paused", code)
	}
	if code := refusal(t, cfg, nil); code != "usage_paused" {
		t.Fatalf("without shared Redis the refusal = %q, want usage_paused", code)
	}
	if !usageStateAnswers(t, cfg) {
		t.Fatal("the check for /readyz says that this Redis does not answer")
	}
	cfg.Redis.QuotaURL = quotaURL(address, 1)
	if code := refusal(t, cfg, shared); code != "" {
		t.Fatalf("an organization without a pause is refused: %q", code)
	}
}

func TestNoQuotaPluginWithoutRedis(t *testing.T) {
	plugin, err := newQuotaPlugin(config.DefaultConfig(), nil)
	if plugin != nil || err != nil {
		t.Fatalf("newQuotaPlugin = %v, %v, want none", plugin, err)
	}
}

func TestQuotaPluginRefusesWhileItsRedisDoesNotAnswer(t *testing.T) {
	address := startTestRedis(t, nil)
	closed, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	_ = closed.Close()
	silent, err := net.Listen("tcp", "127.0.0.1:0") // accepts, never replies
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = silent.Close() })

	for name, tc := range map[string]struct{ url, reason string }{
		"wrong password": {"redis://:other@" + address + "/0", "it refused the password or the database number"},
		"no server":      {quotaURL(closed.Addr().String(), 0), "it cannot be reached"},
		"silent server":  {quotaURL(silent.Addr().String(), 0), "it cannot be reached"},
	} {
		t.Run(name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Redis.QuotaURL = tc.url
			var code string
			started := time.Now()
			log := captureStartLog(t, func() { code = refusal(t, cfg, nil) })
			if code != "budget_state_unavailable" {
				t.Errorf("refusal = %q, want budget_state_unavailable", code)
			}
			if usageStateAnswers(t, cfg) {
				t.Error("the check for /readyz says that this Redis answers")
			}
			// The waits add up to less than 5 seconds; the rest is for a busy machine.
			if took := time.Since(started); took > 15*time.Second {
				t.Errorf("start and one request took %s", took)
			}
			if !strings.Contains(log, tc.reason) {
				t.Errorf("the log does not say %q:\n%s", tc.reason, log)
			}
			for _, secret := range []string{quotaTestPassword, "redis://"} {
				if strings.Contains(log, secret) {
					t.Errorf("the log carries %q:\n%s", secret, log)
				}
			}
		})
	}
}

// The backend's client is redis-py: its URL can carry options that this client
// does not know.
func TestQuotaPluginTakesTheBackendsURLWithItsOptions(t *testing.T) {
	address := startTestRedis(t, map[int]map[string]string{
		2: {"pause:org-1:gateway_requests": time.Now().UTC().Format("2006-01")},
	})
	for name, url := range map[string]string{
		"options":             quotaURL(address, 2) + "?ssl_cert_reqs=required&ssl_ca_certs=/etc/ca.pem&health_check_interval=30&socket_timeout=5&max_connections=10",
		"database as option":  quotaURL(address, 0) + "?db=2",
		"password as option":  "redis://" + address + "/2?password=" + quotaTestPassword,
		"trailing slash, tag": quotaURL(address, 2) + "/#backend",
	} {
		t.Run(name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Redis.QuotaURL = url
			if code := refusal(t, cfg, nil); code != "usage_paused" {
				t.Fatalf("refusal = %q, want usage_paused", code)
			}
		})
	}
}

func TestQuotaURLFollowsTheBackendsCertificateCheck(t *testing.T) {
	for url, skip := range map[string]bool{
		"rediss://redis:6380/0":                        false,
		"rediss://redis:6380/0?ssl_cert_reqs=required": false,
		"rediss://redis:6380/0?ssl_cert_reqs=none":     true,
	} {
		opts, err := quotaRedisOptions(url)
		if err != nil || opts.TLSConfig == nil {
			t.Fatalf("quotaRedisOptions(%q) = %+v, %v, want TLS", url, opts, err)
		}
		if opts.TLSConfig.InsecureSkipVerify != skip {
			t.Errorf("%s: certificate check off = %v, want %v", url, !skip, skip)
		}
	}
}

func TestAWrongQuotaURLStopsTheStartWithoutQuotingIt(t *testing.T) {
	for url, reason := range map[string]string{
		"redis.internal:6379/0":                             "must start with redis:// or rediss://",
		"http://:" + quotaTestPassword + "@redis/0":         "must start with redis:// or rediss://",
		"redis://:" + quotaTestPassword + "@redis:port/0":   "cannot be read as a URL",
		"redis://:" + quotaTestPassword + "@redis/zero":     "names a database that is not a number",
		"redis://$(OWN_USER):" + quotaTestPassword + "@r/0": "uses $(OWN_USER), which is not set for the gateway",
	} {
		cfg := config.DefaultConfig()
		cfg.Redis.QuotaURL = url
		plugin, err := newQuotaPlugin(cfg, nil)
		if err == nil || plugin != nil {
			t.Errorf("newQuotaPlugin(%q) = %v, %v, want an error", url, plugin, err)
			continue
		}
		if !strings.Contains(err.Error(), "AGENTCC_QUOTA_REDIS_URL") || !strings.Contains(err.Error(), reason) {
			t.Errorf("newQuotaPlugin(%q) says %q, want %q", url, err, reason)
		}
		if strings.Contains(err.Error(), quotaTestPassword) {
			t.Errorf("error = %q carries the password", err)
		}
	}
}
