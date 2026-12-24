package config

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"time"
)

// EnvBatchResultRetention is the environment setting of
// BatchesConfig.ResultRetention.
const EnvBatchResultRetention = "AGENTCC_BATCH_RESULT_RETENTION"

const (
	storedBatchRetention = 24 * time.Hour
	memoryBatchRetention = time.Hour
	minBatchRetention    = time.Minute
	maxBatchRetention    = 30 * 24 * time.Hour
)

// BatchesConfig is about the batches of /v1/batches and /-/batches.
type BatchesConfig struct {
	// ResultRetention is how long a finished batch and its results can be
	// read: 1m to 720h. Default 24h, or 1h when only memory holds them.
	ResultRetention time.Duration `yaml:"result_retention" json:"result_retention"`

	// envError refuses the setting in the environment; validate returns it, so
	// that the gateway does not start with another time than the operator set.
	envError string
}

// Retention is ResultRetention with its default. stored says that finished
// batches are kept outside the gateway's memory.
func (c BatchesConfig) Retention(stored bool) time.Duration {
	switch {
	case c.ResultRetention != 0:
		return c.ResultRetention
	case stored:
		return storedBatchRetention
	default:
		return memoryBatchRetention
	}
}

func (c *BatchesConfig) loadEnv() {
	v := strings.TrimSpace(os.Getenv(EnvBatchResultRetention))
	if v == "" {
		return
	}
	d, err := time.ParseDuration(v)
	if err != nil || d < minBatchRetention || d > maxBatchRetention {
		c.envError = fmt.Sprintf("%s must be a duration from 1m to 720h, such as 72h, got %q", EnvBatchResultRetention, v)
		return
	}
	c.ResultRetention = d
}

func (c BatchesConfig) validate() error {
	if c.envError != "" {
		return errors.New(c.envError)
	}
	if d := c.ResultRetention; d != 0 && (d < minBatchRetention || d > maxBatchRetention) {
		return fmt.Errorf("batches.result_retention must be from 1m to 720h, got %s", d)
	}
	return nil
}
