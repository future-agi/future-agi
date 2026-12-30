package config

import (
	"fmt"
	"log/slog"
	"os"
	"strconv"
	"strings"
)

// The environment settings of StateDirConfig.
const (
	EnvStateDir      = "AGENTCC_STATE_DIR"
	EnvStateDirMaxMB = "AGENTCC_STATE_DIR_MAX_MB"
)

const defaultStateDirMaxMB = 4096

// StateDirConfig is the folder in which a gateway without Redis keeps what it
// has accepted, so that a restart does not lose it. One gateway uses a folder.
type StateDirConfig struct {
	// Path is empty to keep this state in memory only.
	Path string `yaml:"path" json:"path"`
	// MaxMB is the most the folder may take. Default 4096.
	MaxMB int64 `yaml:"max_mb" json:"max_mb"`
}

// MaxBytes is MaxMB in bytes, with its default.
func (c StateDirConfig) MaxBytes() int64 {
	if c.MaxMB == 0 {
		return defaultStateDirMaxMB << 20
	}
	return c.MaxMB << 20
}

func (c *StateDirConfig) loadEnv() {
	// Present and empty turns the folder off.
	if v, ok := os.LookupEnv(EnvStateDir); ok {
		c.Path = strings.TrimSpace(v)
	}
	v := strings.TrimSpace(os.Getenv(EnvStateDirMaxMB))
	if v == "" {
		return
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil {
		slog.Warn("ignoring environment variable: not a whole number", "env", EnvStateDirMaxMB, "value", v)
		return
	}
	c.MaxMB = n
}

func (c StateDirConfig) validate() error {
	if c.MaxMB < 0 {
		return fmt.Errorf("state_dir.max_mb must not be negative, got %d", c.MaxMB)
	}
	return nil
}
