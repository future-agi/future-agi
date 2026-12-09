package config

import "testing"

// A guardrail check that errors or times out fails closed by default; an
// operator who sets guardrails.fail_open: true, in the file or through an
// environment reference in it, still gets fail-open.

func TestGuardrailsFailOpenDefaultsToFalse(t *testing.T) {
	if DefaultConfig().Guardrails.FailOpen {
		t.Fatal("DefaultConfig().Guardrails.FailOpen = true, want false")
	}
	c, err := loadYAML(t, "guardrails:\n  enabled: true\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.Guardrails.FailOpen {
		t.Fatal("a config file that sets no guardrails.fail_open loads fail_open true, want false")
	}
}

func TestGuardrailsFailOpenExplicitTrueIsKept(t *testing.T) {
	c, err := loadYAML(t, "guardrails:\n  enabled: true\n  fail_open: true\n")
	if err != nil {
		t.Fatal(err)
	}
	if !c.Guardrails.FailOpen {
		t.Fatal("guardrails.fail_open: true loads false, want true")
	}

	t.Setenv("AGENTCC_TEST_GUARDRAILS_FAIL_OPEN", "true")
	c, err = loadYAML(t, "guardrails:\n  enabled: true\n  fail_open: ${AGENTCC_TEST_GUARDRAILS_FAIL_OPEN}\n")
	if err != nil {
		t.Fatal(err)
	}
	if !c.Guardrails.FailOpen {
		t.Fatal("guardrails.fail_open: ${VAR} with VAR=true loads false, want true")
	}

	c, err = loadYAML(t, "guardrails:\n  enabled: true\n  fail_open: false\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.Guardrails.FailOpen {
		t.Fatal("guardrails.fail_open: false loads true, want false")
	}
}
