package config

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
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

func TestHostedQualificationAllowlistShipsReleaseRecords(t *testing.T) {
	if len(qualificationAllowlist) < 2 {
		t.Fatalf("expected shipped release qualification allowlist entries, got %d", len(qualificationAllowlist))
	}
	surfaces := map[string]bool{}
	for _, q := range qualificationAllowlist {
		if !isSHA256Hex(q.digest) {
			t.Fatalf("shipped qualification %q has invalid digest", q.record)
		}
		if len(q.environments) == 0 {
			t.Fatalf("shipped qualification %q has no environments", q.record)
		}
		surfaces[q.surface] = true
	}
	if !surfaces[qualSurfaceMCP] || !surfaces[qualSurfaceTools] {
		t.Fatalf("shipped qualification allowlist must cover both mcp and tools, got %v", surfaces)
	}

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
		t.Setenv(EnvHostedMCPQualification, DefaultHostedMCPQualificationDigest)
		t.Setenv(EnvHostedToolsQualification, DefaultHostedToolsQualificationDigest)
		if err := loadHostedFixture(t, text); err != nil {
			t.Fatalf("hosted profile refused MCP/tools/triggers with explicit shipped digests: %v", err)
		}
	})

	t.Run("CLOUD_DEPLOYMENT infers deployment environment when explicit digests are supplied", func(t *testing.T) {
		text := qualFixture(t, true, true)
		t.Setenv("AGENTCC_MCP_STATE_KEYS", strings.Repeat("k", 40))
		t.Setenv(EnvDeploymentEnvironment, "")
		t.Setenv("CLOUD_DEPLOYMENT", "US")
		t.Setenv(EnvHostedMCPQualification, DefaultHostedMCPQualificationDigest)
		t.Setenv(EnvHostedToolsQualification, DefaultHostedToolsQualificationDigest)
		if err := loadHostedFixture(t, text); err != nil {
			t.Fatalf("hosted profile refused MCP/tools under CLOUD_DEPLOYMENT=US with explicit digests: %v", err)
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
			{name: "unknown digest", mcp: true, mcpDigest: testDigestA, env: "production"},
			{name: "tools digest supplied for mcp", mcp: true, mcpDigest: DefaultHostedToolsQualificationDigest, env: "staging"},
			{name: "mcp digest supplied for tools", tools: true, toolDigest: DefaultHostedMCPQualificationDigest, env: "staging"},
			{name: "unknown environment", mcp: true, mcpDigest: DefaultHostedMCPQualificationDigest, env: "moon"},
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

func TestHostedQualificationSealedRecordsMatchAllowlist(t *testing.T) {
	qualDir := filepath.Join("..", "..", "..", "release", "security", "qualifications")
	for _, entry := range qualificationAllowlist {
		t.Run(entry.record, func(t *testing.T) {
			recordPath := filepath.Join(qualDir, entry.record+".json")
			raw, err := os.ReadFile(recordPath)
			if err != nil {
				t.Fatalf("missing sealed qualification record %s: %v", recordPath, err)
			}
			sum := sha256.Sum256(raw)
			gotDigest := hex.EncodeToString(sum[:])
			if gotDigest != entry.digest {
				t.Fatalf("sealed record %s sha256 = %s, want allowlist digest %s", recordPath, gotDigest, entry.digest)
			}
			var doc struct {
				Record       string   `json:"record"`
				Surface      string   `json:"surface"`
				Environments []string `json:"environments"`
				FailClosed   bool     `json:"fail_closed"`
			}
			if err := json.Unmarshal(raw, &doc); err != nil {
				t.Fatalf("invalid JSON in %s: %v", recordPath, err)
			}
			if doc.Record != entry.record || doc.Surface != entry.surface || !doc.FailClosed {
				t.Fatalf("sealed record metadata mismatch: got %+v, want record=%s surface=%s fail_closed=true", doc, entry.record, entry.surface)
			}
			if len(doc.Environments) == 0 {
				t.Fatalf("sealed record %s must declare environments", recordPath)
			}
		})
	}
}
