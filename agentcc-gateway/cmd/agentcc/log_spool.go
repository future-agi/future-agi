package main

import (
	"context"
	"log/slog"
	"os"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// The shares of the state folder, in percent, of the request logs that the
// control plane could not take, of those it refuses one by one, and of the
// copy of those that wait in memory.
const (
	logSpoolStatePercent   = 14
	logRefusedStatePercent = 1
	logJournalStatePercent = 5
)

// logSpoolSecret is the file of the state folder with the spool's own key.
const logSpoolSecret = "logs.key"

// logSpoolRecoverTimeout bounds the start-up read of what a killed gateway
// left. What it does not reach is read at the next start.
const logSpoolRecoverTimeout = 30 * time.Second

// newLogSpool is the request-log spool with its key, and the journal of an
// install without Redis with what it recovered. All are nil when the spool is off: neither Redis nor
// a state folder, request logging off, or, with Redis, neither a spool key
// (AGENTCC_LOGSPOOL_KEY) nor a webhook secret to derive one from. A state
// folder keeps a key of its own: the webhook secret can be another one after
// each restart, and what was sealed with the last one would be thrown away.
func newLogSpool(cfg *config.Config, redisClient *redisstate.Client, redisPrefix string, stateRoot *statedir.Root) (spool logspool.Spool, journal *logspool.Journal, recovered logspool.Recovered, key []byte) {
	if cfg.ControlPlane.URL == "" || !cfg.Logging.RequestLogging.Enabled {
		return nil, nil, recovered, nil
	}
	if redisClient == nil && stateRoot == nil {
		slog.Warn("request-log spool off: no Redis and no state folder, so request logs the control plane cannot take are lost on restart")
		return nil, nil, recovered, nil
	}
	key = logspool.MACKey(os.Getenv("AGENTCC_LOGSPOOL_KEY"), cfg.ControlPlane.WebhookSecret)
	dedicated := os.Getenv("AGENTCC_LOGSPOOL_KEY") != ""
	if redisClient == nil && !dedicated {
		var err error
		if key, err = stateRoot.Secret(logSpoolSecret); err != nil {
			slog.Error("request-log spool off: request logs the control plane cannot take are lost on restart", "error", err)
			return nil, nil, recovered, nil
		}
	}
	if len(key) == 0 {
		slog.Warn("request-log spool off: set AGENTCC_LOGSPOOL_KEY (or the webhook secret) to keep undelivered request logs")
		return nil, nil, recovered, nil
	}
	period := cfg.Budgets.DefaultPeriod
	if period == "" {
		period = "monthly"
	}
	if redisClient != nil {
		slog.Info("request-log spool enabled", "store", "redis", "max_bytes", logspool.DefaultMaxBytes, "dedicated_key", dedicated)
		return logspool.NewStore(redisClient, redisPrefix, period, logspool.DefaultMaxBytes), nil, recovered, key
	}

	dir, err := stateRoot.Dir("logs", logSpoolStatePercent)
	var refused *statedir.Dir
	if err == nil {
		refused, err = stateRoot.Dir("logs-refused", logRefusedStatePercent)
	}
	if err != nil {
		slog.Error("request-log spool off: request logs the control plane cannot take are lost on restart", "error", err)
		return nil, nil, recovered, nil
	}
	spool = logspool.NewDirStore(dir, refused, period)
	slog.Info("request-log spool enabled", "store", "state folder", "max_bytes", dir.MaxBytes(), "dedicated_key", dedicated)
	journal, err = logspool.OpenJournal(stateRoot.Share("log-journal", logJournalStatePercent))
	if err != nil {
		slog.Error("request logs that wait for the next send are in memory only; a killed gateway loses them", "error", err)
		return spool, nil, recovered, key
	}
	ctx, cancel := context.WithTimeout(context.Background(), logSpoolRecoverTimeout)
	defer cancel()
	recovered, err = journal.Recover(ctx, spool, key)
	if err != nil {
		slog.Error("some request logs of a gateway that was stopped by force are read again at the next start", "error", err)
	}
	if recovered.Logs > 0 {
		slog.Info("recovered the request logs of a gateway that was stopped by force", "count", recovered.Logs)
	}
	if recovered.DroppedBatches > 0 {
		slog.Warn("request-log spool full: the oldest batches were dropped for them (their spend is kept for the budget seed)",
			"dropped_batches", recovered.DroppedBatches, "dropped_records", recovered.DroppedLogs)
	}
	return spool, journal, recovered, key
}
