package tdbwriter

import (
	"reflect"
	"testing"
)

func TestConfigWithEnv(t *testing.T) {
	env := func(m map[string]string) func(string) string { return func(k string) string { return m[k] } }
	base := Config{URL: "http://yaml:4318", APIKey: "yaml", Database: "yaml_db", MaxRetries: 7}

	got, err := base.WithEnv(env(map[string]string{
		"FI_TRAJECTDB_URL": "https://db.example.test", "FI_TRAJECTDB_API_KEY": "env", "FI_TRAJECTDB_API_KEY_FILE": "/run/key",
		"FI_TRAJECTDB_CA_CERT_FILE": "/run/ca.pem", "FI_TRAJECTDB_ALLOW_INSECURE_HTTP": "true",
		"FI_TRAJECTDB_DATABASE": "traces", "FI_TRAJECTDB_BATCH_MAX_BYTES": "1048576",
	}))
	want := Config{URL: "https://db.example.test", APIKey: "env", APIKeyFile: "/run/key", CACertFile: "/run/ca.pem",
		AllowInsecureHTTP: true, Database: "traces", BatchMaxBytes: 1 << 20, MaxRetries: 7}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("WithEnv = %+v (%v), want %+v", got, err, want)
	}
	if got, err := base.WithEnv(env(nil)); err != nil || !reflect.DeepEqual(got, base) {
		t.Fatalf("WithEnv without settings = %+v (%v), want it unchanged", got, err)
	}
	for name, value := range map[string]string{
		"FI_TRAJECTDB_ALLOW_INSECURE_HTTP": "maybe", "FI_TRAJECTDB_BATCH_MAX_BYTES": "0",
	} {
		if _, err := base.WithEnv(env(map[string]string{name: value})); err == nil {
			t.Errorf("%s=%s was accepted", name, value)
		}
	}
}
