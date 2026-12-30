package main

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/redis/go-redis/v9"
)

// newQuotaPlugin returns the plugin that refuses an organization whose usage is
// paused or whose free requests are used up, or nil without a Redis to read.
//
// The platform backend writes that state to its own Redis. redis.quota_url
// names it: with another database number, even on the same server, the gateway
// would find no pause at all and serve the organization. The plugin refuses
// requests while the Redis does not answer, so an outage at start is a warning.
func newQuotaPlugin(cfg *config.Config, shared *redisstate.Client) (*quotaplugin.Plugin, error) {
	if cfg.Redis.QuotaURL == "" {
		if shared == nil {
			return nil, nil
		}
		slog.Info("quota enforcement enabled", "redis", "shared")
		plugin := quotaplugin.NewResilient(shared, true)
		plugin.WaitForTurn(shared.CheckTurns().Take)
		return plugin, nil
	}

	opts, err := quotaRedisOptions(cfg.Redis.QuotaURL)
	if err != nil {
		return nil, err
	}
	client := redis.NewClient(opts)
	slog.Info("quota enforcement enabled", "redis", "quota_url", "db", opts.DB)

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := client.Ping(ctx).Err(); err != nil {
		reason := "it cannot be reached"
		var reply redis.Error
		var untrusted *tls.CertificateVerificationError
		switch {
		case errors.As(err, &reply):
			reason = "it refused the password or the database number"
		case errors.As(err, &untrusted):
			reason = "its certificate is not trusted here"
		}
		slog.Warn("requests are refused until the Redis of AGENTCC_QUOTA_REDIS_URL answers", "reason", reason)
	}
	plugin := quotaplugin.New(client, true)
	plugin.WaitForTurn(redisstate.NewCheckTurns(client.Options().PoolSize).Take)
	return plugin, nil
}

// newSpendPauseClient has connections of its own to the Redis of quotaURL, for the
// questions of spendPauses. On those of the quota plugin they would hold up the checks of
// requests when that Redis is slow, and a check that waits too long refuses its request.
func newSpendPauseClient(quotaURL string) (*redis.Client, error) {
	opts, err := quotaRedisOptions(quotaURL)
	if err != nil {
		return nil, err
	}
	opts.PoolSize, opts.MinIdleConns = spendPauseAsks, 1
	return redis.NewClient(opts), nil
}

// unfilledVariable is a $(NAME) that Kubernetes left as it was, because no
// variable of that name comes earlier in the container's list.
var unfilledVariable = regexp.MustCompile(`\$\([A-Za-z_][A-Za-z0-9_.-]*\)`)

// quotaRedisOptions reads the backend's REDIS_URL. Its query holds options of
// the backend's Python client (ssl_ca_certs, socket_timeout and others), which
// this client refuses. Only those that choose the database and the login, or
// switch the certificate check off, are followed; a private authority comes
// from SSL_CERT_FILE. No error quotes the address: it can hold the password.
func quotaRedisOptions(raw string) (*redis.Options, error) {
	fail := func(reason string) (*redis.Options, error) {
		return nil, fmt.Errorf("AGENTCC_QUOTA_REDIS_URL (redis.quota_url) %s", reason)
	}
	if name := unfilledVariable.FindString(raw); name != "" {
		return fail("uses " + name + ", which is not set for the gateway")
	}
	address, err := url.Parse(raw)
	if err != nil {
		return fail("cannot be read as a URL; special characters in its password must be percent-encoded")
	}
	if address.Scheme != "redis" && address.Scheme != "rediss" {
		return fail("must start with redis:// or rediss://")
	}
	query := address.Query()
	address.RawQuery, address.Fragment = "", ""
	if db := query.Get("db"); db != "" {
		address.Path = "/" + db
	}
	if name := strings.Trim(address.Path, "/"); name != "" {
		if _, err := strconv.ParseUint(name, 10, 31); err != nil {
			return fail("names a database that is not a number")
		}
	}
	opts, err := redis.ParseURL(address.String())
	if err != nil {
		return fail("is not a Redis address")
	}
	if opts.Username == "" {
		opts.Username = query.Get("username")
	}
	if opts.Password == "" {
		opts.Password = query.Get("password")
	}
	if opts.TLSConfig != nil && strings.EqualFold(query.Get("ssl_cert_reqs"), "none") {
		opts.TLSConfig.InsecureSkipVerify = true //nolint:gosec // the backend's own setting
	}
	// The plugin's own short deadline must end a read that hangs.
	opts.ContextTimeoutEnabled = true
	return opts, nil
}
