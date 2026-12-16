package config

import (
	"strings"
	"testing"
)

func TestInternalServiceListenerAddressValidation(t *testing.T) {
	for _, addr := range []string{"", "127.0.0.1:9001", "[::1]:9001"} {
		cfg := DefaultConfig()
		cfg.Security.InternalListenAddr = addr
		if err := cfg.validateRunAndToolKeys(); err != nil {
			t.Fatalf("valid internal address refused: %v", err)
		}
	}
	for _, addr := range []string{"missing-port", ":9001", "127.0.0.1:invalid", "127.0.0.1:70000"} {
		cfg := DefaultConfig()
		cfg.Security.InternalListenAddr = addr
		if err := cfg.validateRunAndToolKeys(); err == nil || strings.Contains(err.Error(), addr) {
			t.Fatal("invalid internal address needs a value-free validation error")
		}
	}
}
