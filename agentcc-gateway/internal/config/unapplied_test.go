package config

import (
	"strings"
	"testing"
)

// refusedYAML sets each refused setting, with the word its message must hold:
// the setting that works, where there is one.
var refusedYAML = map[string]struct{ body, says string }{
	"security.admin_listen_addr":            {"security:\n  admin_listen_addr: 127.0.0.1:9091\n", "admin.listen_addr, which moves them"},
	"security.trusted_hosts":                {"security:\n  trusted_hosts: [gw.example]\n", "proxy"},
	"runs.envelopes":                        {"runs:\n  envelopes:\n    max_tree_depth: 3\n", "routing.agents.envelopes.defaults.max_calls"},
	"identity.chain_max_hops":               {"identity:\n  chain_max_hops: 2\n", "mcp.max_agent_depth"},
	"logging.request_logging.exclude_paths": {"logging:\n  request_logging:\n    exclude_paths: [/v1/private]\n", "logging.request_logging.enabled"},
	"mcp.responses_passthrough.byok":        {"mcp:\n  responses_passthrough: {byok: deny}\n", "no request is refused"},
	"runtime_tokens.enabled":                {"runtime_tokens:\n  enabled: true\n  issuer: https://runtime.example\n  public_keys:\n    - {kid: k1, public_key: pem}\n", "virtual key"},
	"cache.azure_blob.sas_token":            {"cache:\n  enabled: true\n  backend: azure-blob\n  azure_blob:\n    container: c\n    sas_token: placeholder-sas\n", "connection_string"},
}

// A setting that limits, protects or admits something and that nothing applies
// stops the gateway from starting, and the message says what to use instead.
func TestUnappliedProtectionRefused(t *testing.T) {
	t.Setenv("AZURE_STORAGE_CONNECTION_STRING", "")
	for key, tc := range refusedYAML {
		t.Run(key, func(t *testing.T) {
			_, err := loadYAML(t, tc.body)
			if err == nil {
				t.Fatal("Load accepted a setting that nothing applies")
			}
			for _, want := range []string{key, tc.says, "not applied by this gateway"} {
				if !strings.Contains(err.Error(), want) {
					t.Errorf("%q does not say %q", err, want)
				}
			}
			for _, value := range []string{"placeholder-sas", "gw.example", "/v1/private"} {
				if strings.Contains(err.Error(), value) {
					t.Errorf("%q carries the configured value %q", err, value)
				}
			}
		})
	}
}

// All of them are named at once, so an operator edits the config one time.
func TestUnappliedProtectionsNamedTogether(t *testing.T) {
	_, err := loadYAML(t, "security:\n  trusted_hosts: [gw.example]\nidentity:\n  chain_max_hops: 2\n")
	if err == nil || !strings.Contains(err.Error(), "security.trusted_hosts") || !strings.Contains(err.Error(), "identity.chain_max_hops") {
		t.Fatalf("Load = %v, want both settings named", err)
	}
}

// A config that writes a default, or 0 for no limit, asks for nothing more than
// one that leaves the setting out, and still starts.
func TestUnappliedDefaultsStart(t *testing.T) {
	for name, body := range map[string]string{
		"nothing set": "",
		"defaults":    "security:\n  admin_listen_addr: \"\"\n  trusted_hosts: []\nruns:\n  envelopes: {max_tree_depth: 8, loop_window: 50}\nidentity:\n  chain_max_hops: 8\nruntime_tokens:\n  enabled: false\n",
		"no limit":    "runs:\n  envelopes: {max_tree_depth: 0}\nidentity:\n  chain_max_hops: 0\n",
	} {
		c, err := loadYAML(t, body)
		if err != nil {
			t.Errorf("%s: %v", name, err)
		} else if got := c.UnappliedSettings(); len(got) != 0 {
			t.Errorf("%s: warned about %v", name, got)
		}
	}
}

// A value that asks for less than the default loses no protection, so the
// gateway starts and names it. A path kept out of a log that is off needs no word.
func TestUnappliedLooserValuesStart(t *testing.T) {
	for body, key := range map[string]string{
		"runs:\n  envelopes: {max_tree_depth: 64, loop_threshold: 9, loop_window: 10, fanout_window_s: 5}\n": "runs.envelopes",
		"identity:\n  chain_max_hops: 32\n":                                                    "identity.chain_max_hops",
		"mcp:\n  responses_passthrough: {managed: allow}\n":                                    "mcp.responses_passthrough.managed",
		"logging:\n  request_logging:\n    enabled: false\n    exclude_paths: [/v1/private]\n": "",
	} {
		c, err := loadYAML(t, body)
		if err != nil {
			t.Errorf("%q: %v", body, err)
			continue
		}
		got := c.UnappliedSettings()
		if key == "" && len(got) != 0 || key != "" && (len(got) != 1 || !strings.HasPrefix(got[0], key+" (")) {
			t.Errorf("%q: warned about %v, want %q", body, got, key)
		}
	}
	// One stricter value among looser ones is still refused.
	if _, err := loadYAML(t, "runs:\n  envelopes: {max_tree_depth: 64, loop_threshold: 2}\n"); err == nil {
		t.Error("Load accepted a stricter loop_threshold, which nothing applies")
	}
}

// The key mode decides whose provider key some managed models use, so no
// message may call it unused (TestR602PerOrgAttemptIdentity sends such calls).
func TestManagedKeyModeIsNotCalledUnused(t *testing.T) {
	for _, mode := range []string{UpstreamKeyModeShared, UpstreamKeyModePerOrg, UpstreamKeyModePerOrgWithSharedFallback} {
		c, err := loadYAML(t, "managed: {upstream_key_mode: "+mode+"}\n")
		if err != nil {
			t.Fatal(err)
		}
		if got := c.UnappliedSettings(); len(got) != 0 {
			t.Errorf("%s: warned about %v", mode, got)
		}
	}
}

// The other unapplied settings start the gateway and are named, never with a
// value, for the startup warning.
func TestUnappliedSettingsNamed(t *testing.T) {
	c, err := loadYAML(t, `
security: {request_shield: false, scrub_response_headers: false}
generations: {ttl: 1h}
identity: {grant_cache_ttl: 5s, chain_max_hops: 32}
budgets: {hold: {unpriced: refuse}}
runs: {envelopes: {max_tree_depth: 64}}
responses: {hollow: {mode: retry}}
telemetry: {overhead_header: false}
otel: {propagate_for_agents: false}
cache: {azure_blob: {sas_token: placeholder-sas}}
mcp:
  approvals: {default_ttl: 5m}
  callback_max_calls: 3
  responses_passthrough: {managed: allow}
  oauth: {callback_issuer: "https://issuer.example", callback_signing_key: placeholder-signing-key}
  oauth_adapters: {refresh_skew: 5s}
  metrics: {tool_labels: true}
  shaping: {preview_bytes: 10}
`)
	if err != nil {
		t.Fatal(err)
	}
	got := strings.Join(c.UnappliedSettings(), "\n")
	for _, s := range ignoredSettings {
		if !strings.Contains(got, s.key+" (") {
			t.Errorf("%s is not named:\n%s", s.key, got)
		}
	}
	if strings.Contains(got, "placeholder-") || strings.Contains(got, "issuer.example") {
		t.Errorf("a configured value is named:\n%s", got)
	}
}
