package main

import (
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const (
	stateInMemoryWarning = "Uploaded files, stored responses and batches are kept in memory: they are lost when the gateway restarts. " +
		"Set " + config.EnvStateDir + " to a folder that outlives the gateway, or AGENTCC_REDIS_ADDRESS, to keep them."
	stateDirUnusable = "the state folder cannot be used"
)

// openStateDir opens the folder that keeps the gateway's state on an install
// without Redis. Nil means Redis keeps it, or nothing but memory does. A
// folder that cannot be used does not stop the gateway: its state is then
// kept in memory, as it is without the setting.
func openStateDir(cfg *config.Config, redisClient *redisstate.Client) *statedir.Root {
	if redisClient != nil {
		return nil
	}
	if cfg.StateDir.Path == "" {
		slog.Warn(stateInMemoryWarning)
		return nil
	}
	root, err := statedir.Open(cfg.StateDir.Path, cfg.StateDir.MaxBytes())
	if err != nil {
		slog.Error(stateDirUnusable, "error", err)
		slog.Warn(stateInMemoryWarning)
		return nil
	}
	slog.Info("uploaded files, stored responses, batches and undelivered request logs are kept in the state folder", "path", cfg.StateDir.Path, "max_bytes", cfg.StateDir.MaxBytes())
	return root
}
