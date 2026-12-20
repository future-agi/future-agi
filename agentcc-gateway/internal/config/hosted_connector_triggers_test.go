package config

import (
	"strings"
	"testing"
)

const triggerTestDigest = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"

// The connector trigger surface and the raw API proxy stay off on the hosted
// profile unless the sealed security qualification for the connector runtime
// admits them.
func TestHostedRefusesConnectorTriggerSurface(t *testing.T) {
	cases := []struct {
		name string
		yaml string
		env  map[string]string
	}{
		{name: "admin credential digest", yaml: "admin: {trigger_admin_token_sha256: " + triggerTestDigest + "}\n"},
		{name: "next admin credential digest", yaml: "admin: {trigger_admin_token_sha256_next: " + triggerTestDigest + "}\n"},
		{name: "admin credential digest from env", env: map[string]string{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256": triggerTestDigest}},
		{name: "public url", yaml: "server:\n  connector_trigger_public_url: https://gw.example.com\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			text := hostedFixture(t)
			if strings.HasPrefix(tc.yaml, "server:") {
				text = strings.Replace(text, "server:\n", tc.yaml, 1)
			} else {
				text += tc.yaml
			}
			for k, v := range tc.env {
				t.Setenv(k, v)
			}
			err := loadHostedFixture(t, text)
			if err == nil {
				t.Fatal("hosted profile accepted connector trigger configuration without a qualification")
			}
			if strings.Contains(err.Error(), triggerTestDigest) {
				t.Fatal("error echoed operator value")
			}
		})
	}
}

func TestHostedConnectorTriggerSurfaceQualified(t *testing.T) {
	setQualificationAllowlistForTest(t, qualification{digest: testDigestA, surface: qualSurfaceMCP, environments: []string{"production"}, record: "rec"})
	text := hostedFixture(t) + "admin: {trigger_admin_token_sha256: " + triggerTestDigest + "}\n"
	t.Setenv(EnvHostedMCPQualification, testDigestA)
	t.Setenv(EnvDeploymentEnvironment, "production")
	if err := loadHostedFixture(t, text); err != nil {
		t.Fatalf("qualified hosted profile refused trigger configuration: %v", err)
	}
}

func TestHostedWithoutConnectorTriggerConfigurationLoads(t *testing.T) {
	if err := loadHostedFixture(t, hostedFixture(t)); err != nil {
		t.Fatal(err)
	}
}
