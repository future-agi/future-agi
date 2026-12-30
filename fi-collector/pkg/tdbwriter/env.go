package tdbwriter

import (
	"fmt"
	"strconv"
)

const envPrefix = "FI_TRAJECTDB_"

// WithEnv returns c with every FI_TRAJECTDB_* setting that is not empty laid
// over it: URL, API_KEY, API_KEY_FILE, CA_CERT_FILE, ALLOW_INSECURE_HTTP,
// DATABASE and BATCH_MAX_BYTES. The collector and its tools share it.
func (c Config) WithEnv(getenv func(string) string) (Config, error) {
	for name, target := range map[string]*string{
		"URL": &c.URL, "API_KEY": &c.APIKey, "API_KEY_FILE": &c.APIKeyFile, "CA_CERT_FILE": &c.CACertFile, "DATABASE": &c.Database,
	} {
		if v := getenv(envPrefix + name); v != "" {
			*target = v
		}
	}
	if v := getenv(envPrefix + "ALLOW_INSECURE_HTTP"); v != "" {
		allow, err := strconv.ParseBool(v)
		if err != nil {
			return c, fmt.Errorf("%sALLOW_INSECURE_HTTP must be true or false", envPrefix)
		}
		c.AllowInsecureHTTP = allow
	}
	if v := getenv(envPrefix + "BATCH_MAX_BYTES"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n <= 0 {
			return c, fmt.Errorf("%sBATCH_MAX_BYTES must be a positive number of bytes", envPrefix)
		}
		c.BatchMaxBytes = n
	}
	return c, nil
}
