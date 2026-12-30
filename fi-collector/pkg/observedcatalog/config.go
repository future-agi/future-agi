package observedcatalog

import (
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

// RuntimeConfig selects how the collector hands observations on: `kafka`
// publishes them for fi-property-catalog-consumer, `direct` writes the index
// itself with the same sink (installs without Kafka). Both replay the spool.
type RuntimeConfig struct {
	Mode           string          `yaml:"mode"`
	Kafka          KafkaConfig     `yaml:"kafka"`
	TrajectDB      TrajectDBConfig `yaml:"trajectdb"`
	Spool          SpoolConfig     `yaml:"spool"`
	Limits         Limits          `yaml:"limits"`
	ReplayInterval time.Duration   `yaml:"replay_interval"`
}

const envPrefix = "FI_OBSERVED_CATALOG_"

func KafkaConfigFromEnv(getenv func(string) string) (KafkaConfig, error) {
	c := KafkaConfig{}
	return kafkaFromEnv(c, getenv)
}

func kafkaFromEnv(c KafkaConfig, getenv func(string) string) (KafkaConfig, error) {
	if raw := getenv(envPrefix + "KAFKA_BROKERS"); raw != "" {
		c.Brokers = nil
		for _, broker := range strings.Split(raw, ",") {
			c.Brokers = append(c.Brokers, strings.TrimSpace(broker))
		}
	}
	if v := getenv(envPrefix + "KAFKA_TOPIC"); v != "" {
		c.Topic = v
	}
	if v := getenv(envPrefix + "KAFKA_GROUP"); v != "" {
		c.Group = v
	}
	if v := getenv(envPrefix + "KAFKA_OFFSET_RESET"); v != "" {
		c.OffsetResetPolicy = v
	}
	if v := getenv(envPrefix + "KAFKA_CLIENT_ID"); v != "" {
		c.ClientID = v
	}
	if err := durationEnv(getenv, "KAFKA_TIMEOUT", &c.Timeout, 30*time.Second); err != nil {
		return c, err
	}
	// Optional: the topic's retention.ms. Unset, 0 and -1 (unlimited) mean unknown.
	if raw := getenv(envPrefix + "KAFKA_RETENTION_MS"); raw != "" {
		ms, err := strconv.ParseInt(raw, 10, 64)
		if err != nil || ms < -1 || ms > maxRetentionMS {
			return c, fmt.Errorf("%sKAFKA_RETENTION_MS must be -1 or a non-negative integer of at most %d milliseconds", envPrefix, int64(maxRetentionMS))
		}
		c.Retention = time.Duration(max(ms, 0)) * time.Millisecond
	}
	// Optional: the topic's retention.bytes. Unset, 0 and -1 (unlimited) mean unknown.
	if raw := getenv(envPrefix + "KAFKA_RETENTION_BYTES"); raw != "" {
		bytes, err := strconv.ParseInt(raw, 10, 64)
		if err != nil || bytes < -1 {
			return c, fmt.Errorf("%sKAFKA_RETENTION_BYTES must be -1 or a non-negative integer", envPrefix)
		}
		c.RetentionBytes = max(bytes, 0)
	}
	return c.normalized()
}

// maxRetentionMS bounds the retention so its conversion to a duration cannot overflow.
const maxRetentionMS = 1 << 40

// LimitsFromEnv is shared by live ingestion and backfill. Eligibility does
// not depend on independently configured transport or page byte limits.
func LimitsFromEnv(getenv func(string) string) (Limits, error) {
	limits := DefaultLimits()
	for suffix, target := range map[string]*int{"MAX_KEYS_PER_SPAN": &limits.MaxKeysPerSpan, "MAX_ARRAY_MEMBERS_PER_SPAN": &limits.MaxArrayMembersPerSpan} {
		if value := getenv(envPrefix + suffix); value != "" {
			n, err := strconv.Atoi(value)
			if err != nil || n <= 0 {
				return limits, fmt.Errorf("%s%s must be positive", envPrefix, suffix)
			}
			*target = n
		}
	}
	if limits.MaxKeysPerSpan > 4096 || limits.MaxArrayMembersPerSpan > 16384 {
		return limits, fmt.Errorf("observedcatalog: extraction limits exceed ceilings")
	}
	return limits, nil
}

// TrajectDBConfigFromEnv is where the index is, for a process that has only the
// environment (the Kafka consumer, the backfill).
func TrajectDBConfigFromEnv(getenv func(string) string) (TrajectDBConfig, error) {
	collector, err := tdbwriter.Config{}.WithEnv(getenv)
	if err != nil {
		return TrajectDBConfig{}, err
	}
	return trajectDBFromEnv(TrajectDBConfig{}, collector, getenv)
}

// trajectDBFromEnv lays the FI_OBSERVED_CATALOG_TRAJECTDB_* settings over c.
// Without a URL of its own the index is on the server the spans go to: it then
// takes the collector's settings where it has none. A URL of its own takes
// nothing, so the collector's key is never sent to another server.
func trajectDBFromEnv(c TrajectDBConfig, collector tdbwriter.Config, getenv func(string) string) (TrajectDBConfig, error) {
	const prefix = "TRAJECTDB_"
	for suffix, target := range map[string]*string{
		"URL": &c.URL, "API_KEY": &c.APIKey, "API_KEY_FILE": &c.APIKeyFile, "CA_CERT_FILE": &c.CACertFile, "DATABASE": &c.Database,
	} {
		if value := getenv(envPrefix + prefix + suffix); value != "" {
			*target = value
		}
	}
	if value := getenv(envPrefix + prefix + "ALLOW_INSECURE_HTTP"); value != "" {
		allow, err := strconv.ParseBool(value)
		if err != nil {
			return c, fmt.Errorf("%s%sALLOW_INSECURE_HTTP must be true or false", envPrefix, prefix)
		}
		c.AllowInsecureHTTP = allow
	}
	if err := durationEnv(getenv, prefix+"TIMEOUT", &c.Timeout, maxRequestTimeout); err != nil {
		return c, err
	}
	if c.Timeout == 0 {
		c.Timeout = 10 * time.Second
	}
	if c.URL == "" {
		c.URL = collector.URL
		if c.APIKey == "" && c.APIKeyFile == "" {
			c.APIKey, c.APIKeyFile = collector.APIKey, collector.APIKeyFile
		}
		if c.CACertFile == "" {
			c.CACertFile = collector.CACertFile
		}
		if c.Database == "" {
			c.Database = collector.Database
		}
		c.AllowInsecureHTTP = c.AllowInsecureHTTP || collector.AllowInsecureHTTP
	}
	if c.Database == "" {
		c.Database = "default"
	}
	return c, nil
}

// RuntimeFromEnv lays the FI_OBSERVED_CATALOG_* settings over c. collector is
// where the collector writes its spans (see trajectDBFromEnv).
func RuntimeFromEnv(c RuntimeConfig, collector tdbwriter.Config, getenv func(string) string) (RuntimeConfig, error) {
	for _, name := range []string{"FI_CATALOG_MODE", "FI_PROPERTY_CATALOG_MODE"} {
		if value := getenv(name); value != "" && value != "disabled" {
			return c, fmt.Errorf("%s is obsolete; configure FI_OBSERVED_CATALOG_MODE", name)
		}
	}
	if value := getenv(envPrefix + "MODE"); value != "" {
		c.Mode = value
	}
	if c.Mode == "" {
		c.Mode = "disabled"
	}
	if c.Mode != "disabled" && c.Mode != "kafka" && c.Mode != "direct" {
		return c, fmt.Errorf("FI_OBSERVED_CATALOG_MODE must be disabled, kafka or direct")
	}
	if c.Mode == "disabled" {
		return c, nil
	}
	var err error
	if c.Mode == "kafka" {
		c.Kafka, err = kafkaFromEnv(c.Kafka, getenv)
	} else {
		c.TrajectDB, err = trajectDBFromEnv(c.TrajectDB, collector, getenv)
		// deploy/standalone/bin/start looks for "FI_OBSERVED_CATALOG_MODE=direct"
		// to tell whether a collector binary supports direct mode.
		if err == nil && c.TrajectDB.URL == "" {
			err = fmt.Errorf("FI_OBSERVED_CATALOG_MODE=direct requires FI_OBSERVED_CATALOG_TRAJECTDB_URL or FI_TRAJECTDB_URL")
		}
	}
	if err != nil {
		return c, err
	}
	if value := getenv(envPrefix + "SPOOL_DIR"); value != "" {
		c.Spool.Directory = value
	}
	if c.Spool.Directory == "" {
		c.Spool.Directory = "/var/lib/fi-collector/observed-catalog"
	}
	if c.Spool.MaxFiles == 0 {
		c.Spool.MaxFiles = 10000
	}
	if c.Spool.MaxBytes == 0 {
		c.Spool.MaxBytes = 512 << 20
	}
	if c.ReplayInterval == 0 {
		c.ReplayInterval = time.Second
	}
	c.Limits, err = LimitsFromEnv(getenv)
	if err != nil {
		return c, err
	}
	for suffix, target := range map[string]*int{"MAX_SPOOL_FILES": &c.Spool.MaxFiles} {
		if value := getenv(envPrefix + suffix); value != "" {
			n, err := strconv.Atoi(value)
			if err != nil || n <= 0 {
				return c, fmt.Errorf("%s%s must be a positive integer", envPrefix, suffix)
			}
			*target = n
		}
	}
	if value := getenv(envPrefix + "MAX_SPOOL_BYTES"); value != "" {
		n, err := strconv.ParseInt(value, 10, 64)
		if err != nil || n <= 0 {
			return c, fmt.Errorf("FI_OBSERVED_CATALOG_MAX_SPOOL_BYTES must be positive")
		}
		c.Spool.MaxBytes = n
	}
	if err := durationEnv(getenv, "REPLAY_INTERVAL", &c.ReplayInterval, time.Minute); err != nil {
		return c, err
	}
	if c.ReplayInterval <= 0 || c.ReplayInterval > time.Minute || c.Limits.MaxKeysPerSpan <= 0 || c.Limits.MaxKeysPerSpan > 4096 || c.Limits.MaxArrayMembersPerSpan <= 0 || c.Limits.MaxArrayMembersPerSpan > 16384 {
		return c, fmt.Errorf("observedcatalog: invalid runtime limits")
	}
	return c, nil
}

func durationEnv(getenv func(string) string, suffix string, target *time.Duration, max time.Duration) error {
	if value := getenv(envPrefix + suffix); value != "" {
		d, err := time.ParseDuration(value)
		if err != nil || d <= 0 || d > max {
			return fmt.Errorf("%s%s must be a positive duration no greater than %s", envPrefix, suffix, max)
		}
		*target = d
	}
	return nil
}
