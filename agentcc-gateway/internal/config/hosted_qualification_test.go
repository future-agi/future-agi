package config

import (
	"bytes"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	testDigestA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	testDigestB = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
)

// setQualificationAllowlistForTest injects entries; only _test.go uses it.
func setQualificationAllowlistForTest(t *testing.T, entries ...qualification) {
	t.Helper()
	old := qualificationAllowlist
	qualificationAllowlist = entries
	t.Cleanup(func() { qualificationAllowlist = old })
}

const mcpOn = "mcp: {enabled: false}"
const toolsOn = "tools: {enabled: false}"

func qualFixture(t *testing.T, mcp, tools bool) string {
	text := hostedFixture(t)
	if mcp {
		text = strings.Replace(text, mcpOn, "mcp: {enabled: true}", 1)
	}
	if tools {
		text = strings.Replace(text, toolsOn, "tools: {enabled: true}", 1)
	}
	return text
}

func TestHostedQualification(t *testing.T) {
	entry := func(d, surface, rec string, envs ...string) qualification {
		return qualification{digest: d, surface: surface, environments: envs, record: rec}
	}
	cases := []struct {
		name       string
		allow      []qualification
		mcp, tools bool
		mcpDigest  string
		toolDigest string
		env        string
		wantErr    bool
	}{
		{name: "no qualification mcp refused", mcp: true, wantErr: true},
		{name: "no qualification tools refused", tools: true, wantErr: true},
		{name: "unknown digest refused", mcp: true, mcpDigest: testDigestA, env: "production", wantErr: true},
		{name: "malformed digest refused", mcp: true, mcpDigest: "not-a-digest", env: "production",
			allow: []qualification{entry("not-a-digest", "mcp", "r", "production")}, wantErr: true},
		{name: "staging entry does not lift production", mcp: true, mcpDigest: testDigestA, env: "production",
			allow: []qualification{entry(testDigestA, "mcp", "r", "staging")}, wantErr: true},
		{name: "empty environments admits nothing", mcp: true, mcpDigest: testDigestA, env: "production",
			allow: []qualification{entry(testDigestA, "mcp", "r")}, wantErr: true},
		{name: "absent environment admits nothing", mcp: true, mcpDigest: testDigestA,
			allow: []qualification{entry(testDigestA, "mcp", "r", "production")}, wantErr: true},
		{name: "unknown environment admits nothing", mcp: true, mcpDigest: testDigestA, env: "moon",
			allow: []qualification{entry(testDigestA, "mcp", "r", "moon")}, wantErr: true},
		{name: "mcp entry never lifts tools", tools: true, toolDigest: testDigestA, env: "production",
			allow: []qualification{entry(testDigestA, "mcp", "r", "production")}, wantErr: true},
		{name: "tools entry never lifts mcp", mcp: true, mcpDigest: testDigestA, env: "production",
			allow: []qualification{entry(testDigestA, "tools", "r", "production")}, wantErr: true},
		{name: "mcp qualified tools not", mcp: true, tools: true, mcpDigest: testDigestA, env: "production",
			allow: []qualification{entry(testDigestA, "mcp", "r", "production")}, wantErr: true},
		{name: "tools qualified mcp not", mcp: true, tools: true, toolDigest: testDigestB, env: "production",
			allow: []qualification{entry(testDigestB, "tools", "r", "production")}, wantErr: true},
		{name: "mcp accepted", mcp: true, mcpDigest: testDigestA, env: "production",
			allow: []qualification{entry(testDigestA, "mcp", "mcp-record", "production")}},
		{name: "tools accepted", tools: true, toolDigest: testDigestB, env: "staging",
			allow: []qualification{entry(testDigestB, "tools", "tools-record", "staging", "production")}},
		{name: "both accepted", mcp: true, tools: true, mcpDigest: testDigestA, toolDigest: testDigestB, env: "production",
			allow: []qualification{entry(testDigestA, "mcp", "mcp-record", "production"), entry(testDigestB, "tools", "tools-record", "production")}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			setQualificationAllowlistForTest(t, tc.allow...)
			text := qualFixture(t, tc.mcp, tc.tools)
			t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
			t.Setenv(EnvHostedMCPQualification, tc.mcpDigest)
			t.Setenv(EnvHostedToolsQualification, tc.toolDigest)
			t.Setenv(EnvDeploymentEnvironment, tc.env)
			var buf bytes.Buffer
			prev := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
			defer slog.SetDefault(prev)
			err := loadHostedFixture(t, text)
			if tc.wantErr {
				if err == nil {
					t.Fatal("gate lifted without a valid qualification")
				}
				for _, v := range []string{tc.mcpDigest, tc.toolDigest} {
					if v != "" && strings.Contains(err.Error(), v) {
						t.Fatal("error echoed operator value")
					}
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			log := buf.String()
			if tc.mcp && !strings.Contains(log, "mcp-record") || tc.tools && !strings.Contains(log, "tools-record") {
				t.Fatalf("accepted record name not logged: %s", log)
			}
			if strings.Contains(log, testDigestA) || strings.Contains(log, testDigestB) {
				t.Fatal("log contains digest")
			}
		})
	}
}

// Digests compiled into earlier builds with no issued record behind them.
const (
	priorMCPDigest   = "7956758e65d98e91d533953dd89f4e1e691f1bc484bfd8b95a2d8e6bb58e68ef"
	priorToolsDigest = "8297b693c1ee0027c03d971250a3fe9b49a3047b7a9004e5efa237b455c8b41b"
)

func TestHostedQualificationAllowlistShipsEmpty(t *testing.T) {
	if len(qualificationAllowlist) != 0 {
		t.Fatalf("shipped qualification allowlist has %d entries, want none until a record is issued", len(qualificationAllowlist))
	}

	t.Run("earlier compiled digests keep hosted mcp and tools off", func(t *testing.T) {
		for _, env := range []string{"staging", "production"} {
			t.Run(env, func(t *testing.T) {
				text := qualFixture(t, true, true)
				t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
				t.Setenv(EnvDeploymentEnvironment, env)
				t.Setenv("CLOUD_DEPLOYMENT", "")
				t.Setenv(EnvHostedMCPQualification, priorMCPDigest)
				t.Setenv(EnvHostedToolsQualification, priorToolsDigest)
				if err := loadHostedFixture(t, text); err == nil {
					t.Fatal("hosted profile admitted MCP/tools with a digest missing from the allowlist")
				}
			})
		}
	})
}

// testReleaseAllowlist stands in for issued records: MCP on testDigestA and
// tools on testDigestB, in staging and production.
func testReleaseAllowlist(t *testing.T) {
	t.Helper()
	envs := []string{"staging", "production"}
	setQualificationAllowlistForTest(t,
		qualification{digest: testDigestA, surface: qualSurfaceMCP, environments: envs, record: "test-hosted-mcp"},
		qualification{digest: testDigestB, surface: qualSurfaceTools, environments: envs, record: "test-hosted-tools"},
	)
}

func TestHostedQualificationWithAnIssuedRecord(t *testing.T) {
	testReleaseAllowlist(t)

	t.Run("missing digests fail closed even with deployment environment set", func(t *testing.T) {
		for _, tc := range []struct {
			name  string
			mcp   bool
			tools bool
			env   string
			cloud string
		}{
			{name: "mcp missing digest with env", mcp: true, env: "production"},
			{name: "tools missing digest with env", tools: true, env: "staging"},
			{name: "mcp and tools missing digest with CLOUD_DEPLOYMENT", mcp: true, tools: true, cloud: "US"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				text := qualFixture(t, tc.mcp, tc.tools)
				t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
				t.Setenv(EnvDeploymentEnvironment, tc.env)
				t.Setenv("CLOUD_DEPLOYMENT", tc.cloud)
				t.Setenv(EnvHostedMCPQualification, "")
				t.Setenv(EnvHostedToolsQualification, "")
				if err := loadHostedFixture(t, text); err == nil {
					t.Fatal("hosted profile admitted surface without an operator-supplied qualification digest")
				}
			})
		}
	})

	t.Run("hosted mcp, managed servers, tools and triggers load with explicit release digests", func(t *testing.T) {
		text := qualFixture(t, true, true)
		text = strings.Replace(
			text,
			"mcp: {enabled: true}",
			"mcp:\n  enabled: true\n  managed_servers:\n    search:\n      url: https://search.example.com/mcp\n      price_card: {capability: search, vendor: tavily, sku: standard}",
			1,
		)
		text += "admin: {trigger_admin_token_sha256: " + triggerTestDigest + "}\n"
		t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
		t.Setenv(EnvDeploymentEnvironment, "staging")
		t.Setenv(EnvHostedMCPQualification, testDigestA)
		t.Setenv(EnvHostedToolsQualification, testDigestB)
		if err := loadHostedFixture(t, text); err != nil {
			t.Fatalf("hosted profile kept MCP/tools/triggers off with allowlisted digests: %v", err)
		}
	})

	t.Run("CLOUD_DEPLOYMENT infers deployment environment when explicit digests are supplied", func(t *testing.T) {
		text := qualFixture(t, true, true)
		t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
		t.Setenv(EnvDeploymentEnvironment, "")
		t.Setenv("CLOUD_DEPLOYMENT", "US")
		t.Setenv(EnvHostedMCPQualification, testDigestA)
		t.Setenv(EnvHostedToolsQualification, testDigestB)
		if err := loadHostedFixture(t, text); err != nil {
			t.Fatalf("hosted profile kept MCP/tools off under CLOUD_DEPLOYMENT=US with allowlisted digests: %v", err)
		}
	})

	t.Run("wrong digest, wrong surface, and unknown environment fail closed", func(t *testing.T) {
		for _, tc := range []struct {
			name       string
			mcp, tools bool
			mcpDigest  string
			toolDigest string
			env        string
		}{
			{name: "unknown digest", mcp: true, mcpDigest: priorMCPDigest, env: "production"},
			{name: "tools digest supplied for mcp", mcp: true, mcpDigest: testDigestB, env: "staging"},
			{name: "mcp digest supplied for tools", tools: true, toolDigest: testDigestA, env: "staging"},
			{name: "unknown environment", mcp: true, mcpDigest: testDigestA, env: "moon"},
			{name: "environment the record does not cover", mcp: true, mcpDigest: testDigestA, env: "development"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				text := qualFixture(t, tc.mcp, tc.tools)
				t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
				t.Setenv(EnvDeploymentEnvironment, tc.env)
				t.Setenv("CLOUD_DEPLOYMENT", "")
				t.Setenv(EnvHostedMCPQualification, tc.mcpDigest)
				t.Setenv(EnvHostedToolsQualification, tc.toolDigest)
				if err := loadHostedFixture(t, text); err == nil {
					t.Fatalf("hosted profile accepted invalid qualification (%s)", tc.name)
				}
			})
		}
	})
}

func TestSelfHostedIgnoresQualification(t *testing.T) {
	t.Setenv("AGENTCC_DEPLOYMENT_PROFILE", "self-hosted")
	t.Setenv(EnvHostedMCPQualification, testDigestA)
	c := &Config{}
	c.MCP.Enabled = true
	c.Tools.Enabled = true
	if err := c.validateHosted(); err != nil {
		t.Fatal(err)
	}
}

func TestHostedDeploymentProfileAndTriggerReport(t *testing.T) {
	t.Setenv(EnvDeploymentProfile, "hosted")
	text := qualFixture(t, false, false) + "managed: {spend_guard: {max_usd_per_minute: 5}}\n"
	path := filepath.Join(t.TempDir(), "cfg.yaml")
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load hosted: %v", err)
	}
	if cfg.DeploymentProfile() != "hosted" {
		t.Fatalf("DeploymentProfile() = %q, want hosted", cfg.DeploymentProfile())
	}
	if cfg.MCP.Enabled || cfg.Tools.Enabled || cfg.ConnectorTriggersConfigured() {
		t.Fatalf("hosted unqualified surfaces must stay off: mcp=%v tools=%v triggers=%v",
			cfg.MCP.Enabled, cfg.Tools.Enabled, cfg.ConnectorTriggersConfigured())
	}
}
