package auth

import (
	"fmt"
	"net"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// Config controls the auth extension. Auth is always active when PGWrite
// is set — without it, spans land with empty project_id (unusable).
type Config struct {
	PGWrite     string        `yaml:"pg_write"`
	PGRead      string        `yaml:"pg_read"`
	RedisAddr   string        `yaml:"redis_addr"`
	RedisPass   string        `yaml:"redis_password"`
	CacheTTL    time.Duration `yaml:"cache_ttl"`
	WarmTTL     time.Duration `yaml:"warm_ttl"`
	PGPoolRead  int           `yaml:"pg_pool_read"`
	PGPoolWrite int           `yaml:"pg_pool_write"`
	// PIIMaxAge is the longest a project's PII redaction setting is served
	// as fresh after it was read from the primary; an older reading is stale
	// and is read again. 0 → 30s.
	PIIMaxAge time.Duration `yaml:"pii_max_age"`
	// UsageEvents controls billing events on the usage:events Redis stream
	// (USAGE_EVENTS_ENABLED). Unset means on, as before this setting existed.
	// Only Future AGI Cloud runs their consumer, so self-hosted installs set
	// it to false: without a consumer the stream only grows until Redis is
	// full.
	UsageEvents *bool `yaml:"usage_events"`
	// UsageEventsMaxLen caps that stream (USAGE_EVENTS_MAX_LEN); 0 → default.
	UsageEventsMaxLen int64 `yaml:"usage_events_max_len"`
	// MaxProjectVersionKeys caps the distinct project versions one request
	// resolves (FI_MAX_PROJECT_VERSION_KEYS); the rest stay unversioned.
	// 0 or below → MaxProjectVersionKeysPerRequest.
	MaxProjectVersionKeys int `yaml:"max_project_version_keys"`
	// APISecretPepper and APISecretPeppersRetired verify hmac-sha256$<id>$<hex>
	// hashes in accounts_orgapikey.secret_key_hash.
	APISecretPepper         string `yaml:"api_secret_pepper"`
	APISecretPeppersRetired string `yaml:"api_secret_peppers_retired"`
	// CloudDeployment holds the CLOUD_DEPLOYMENT region (US, EU, DEV) for
	// Future AGI Cloud installs. Unset or any other value (including "false")
	// means a self-hosted install where Cloud free-tier hard caps do not apply.
	CloudDeployment string `yaml:"cloud_deployment"`
}

// ValidateAPISecretPeppers checks that any configured current pepper satisfies
// the shared minimum length requirement before opening pools or serving OTLP.
func (c Config) ValidateAPISecretPeppers() error {
	_, err := newSecretMatcher(c.APISecretPepper, c.APISecretPeppersRetired)
	return err
}

// UsageEventsOn reports whether the collector writes usage events: unless
// configured otherwise, it does.
func (c Config) UsageEventsOn() bool {
	return c.UsageEvents == nil || *c.UsageEvents
}

// IsCloudDeployment reports whether deployment names a Future AGI Cloud region
// (US, EU, DEV), matching tfc.ee_loader.is_cloud_env and
// agentcc-gateway/internal/config.IsCloudDeployment. Any other value, including
// empty or "false", means a self-hosted install.
func IsCloudDeployment(deployment string) bool {
	switch strings.ToUpper(strings.TrimSpace(deployment)) {
	case "US", "EU", "DEV":
		return true
	default:
		return false
	}
}

// CloudDeploymentOn reports whether the collector is configured for a Future
// AGI Cloud region (CLOUD_DEPLOYMENT=US|EU|DEV).
func (c Config) CloudDeploymentOn() bool {
	return IsCloudDeployment(c.CloudDeployment)
}

// EndpointFromEnv builds a PostgreSQL URL from separate endpoint fields. No
// fields returns ("", nil); partial or invalid fields are errors, never a silent
// fallback. PASSWORD is optional; absent passwords use pgx's normal resolution.
// TLS options are deliberately not set here: pgx honors the same PGSSLMODE and
// PGSSL* certificate environment as Python/libpq instead of forcing plaintext.
func EndpointFromEnv(getenv func(string) string, prefix string) (string, error) {
	host, port, database, user := getenv(prefix+"_HOST"), getenv(prefix+"_PORT"), getenv(prefix+"_DATABASE"), getenv(prefix+"_USER")
	password := getenv(prefix + "_PASSWORD")
	if host == "" && port == "" && database == "" && user == "" && password == "" {
		return "", nil
	}
	for _, field := range []struct{ name, value string }{
		{"HOST", host}, {"PORT", port}, {"DATABASE", database}, {"USER", user},
	} {
		if field.value == "" {
			return "", fmt.Errorf("%s endpoint fields require %s_%s", prefix, prefix, field.name)
		}
	}
	if strings.Contains(host, ":") {
		if _, err := netip.ParseAddr(host); err != nil {
			return "", fmt.Errorf("%s_HOST must be a hostname or an unbracketed IP address (port is separate)", prefix)
		}
	} else if strings.ContainsAny(host, " \t\r\n/?#@,\\[]%") {
		return "", fmt.Errorf("%s_HOST must be a hostname or an IP address", prefix)
	}
	parsedPort, err := strconv.Atoi(port)
	if err != nil || parsedPort < 1 || parsedPort > 65535 {
		return "", fmt.Errorf("%s_PORT must be an integer from 1 to 65535", prefix)
	}
	credentials := url.User(user)
	if password != "" {
		credentials = url.UserPassword(user, password)
	}
	endpoint := &url.URL{
		Scheme: "postgres",
		Host:   net.JoinHostPort(host, strconv.Itoa(parsedPort)),
		Path:   "/" + database,
		User:   credentials,
	}
	if strings.HasPrefix(database, "/") {
		// pgx trims all leading slashes from URL paths. A query parameter
		// preserves these valid database names without interpolating options.
		endpoint.Path = ""
		endpoint.RawQuery = url.Values{"dbname": {database}}.Encode()
	}
	return endpoint.String(), nil
}

func (c *Config) IsEnabled() bool {
	return c.PGWrite != ""
}

func (c *Config) defaults() {
	if c.CacheTTL == 0 {
		c.CacheTTL = 5 * time.Minute
	}
	if c.WarmTTL == 0 {
		c.WarmTTL = 1 * time.Hour
	}
	if c.PGPoolRead == 0 {
		c.PGPoolRead = 5
	}
	if c.PGPoolWrite == 0 {
		c.PGPoolWrite = 2
	}
	if c.PGRead == "" {
		c.PGRead = c.PGWrite
	}
	if c.PIIMaxAge == 0 {
		c.PIIMaxAge = defaultPIIMaxAge
	}
	// defaults cannot refuse a value, so an out-of-range PIIMaxAge is clamped
	// to [minPIIMaxAge, CacheTTL] instead. The floor wins when CacheTTL is
	// below it, so the refresh loop never runs more often than every 500ms.
	if c.PIIMaxAge > c.CacheTTL {
		c.PIIMaxAge = c.CacheTTL
	}
	if c.PIIMaxAge < minPIIMaxAge {
		c.PIIMaxAge = minPIIMaxAge
	}
}
