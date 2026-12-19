package observedcatalog

import (
	"bytes"
	"log/slog"
	"strings"
	"testing"

	"github.com/twmb/franz-go/pkg/kgo"
)

func TestKafkaConfigOffsetResetPolicy(t *testing.T) {
	base := KafkaConfig{
		Brokers: []string{"127.0.0.1:9092"},
		Topic:   "test-topic",
		Group:   "test-group",
	}

	got, err := base.normalized()
	if err != nil {
		t.Fatalf("default normalized() error = %v", err)
	}
	if got.OffsetResetPolicy != OffsetResetEarliest {
		t.Fatalf("default OffsetResetPolicy = %q, want %q", got.OffsetResetPolicy, OffsetResetEarliest)
	}

	for _, tc := range []struct {
		in   string
		want string
	}{
		{"earliest", OffsetResetEarliest},
		{"  EARLIEST ", OffsetResetEarliest},
		{"latest", OffsetResetLatest},
		{"Latest", OffsetResetLatest},
		{"none", OffsetResetNone},
		{"NONE", OffsetResetNone},
	} {
		cfg := base
		cfg.OffsetResetPolicy = tc.in
		norm, err := cfg.normalized()
		if err != nil {
			t.Fatalf("normalized(%q) unexpected error = %v", tc.in, err)
		}
		if norm.OffsetResetPolicy != tc.want {
			t.Fatalf("normalized(%q) = %q, want %q", tc.in, norm.OffsetResetPolicy, tc.want)
		}
	}

	bad := base
	bad.OffsetResetPolicy = "bogus"
	if _, err := bad.normalized(); err == nil {
		t.Fatalf("expected error for invalid offset_reset_policy")
	}
}

func TestKafkaConfigFromEnvOffsetReset(t *testing.T) {
	env := map[string]string{
		"FI_OBSERVED_CATALOG_KAFKA_BROKERS":      "127.0.0.1:9092",
		"FI_OBSERVED_CATALOG_KAFKA_TOPIC":        "test-topic",
		"FI_OBSERVED_CATALOG_KAFKA_GROUP":        "test-group",
		"FI_OBSERVED_CATALOG_KAFKA_OFFSET_RESET": "latest",
	}
	cfg, err := KafkaConfigFromEnv(func(k string) string { return env[k] })
	if err != nil {
		t.Fatalf("KafkaConfigFromEnv() error = %v", err)
	}
	if cfg.OffsetResetPolicy != OffsetResetLatest {
		t.Fatalf("OffsetResetPolicy = %q, want %q", cfg.OffsetResetPolicy, OffsetResetLatest)
	}

	env["FI_OBSERVED_CATALOG_KAFKA_OFFSET_RESET"] = "invalid"
	if _, err := KafkaConfigFromEnv(func(k string) string { return env[k] }); err == nil {
		t.Fatalf("expected error for invalid FI_OBSERVED_CATALOG_KAFKA_OFFSET_RESET")
	}
}

func TestConsumeResetOffset(t *testing.T) {
	if got := consumeResetOffset(OffsetResetEarliest); got != kgo.NewOffset().AtStart() {
		t.Fatalf("earliest offset = %+v, want AtStart", got)
	}
	if got := consumeResetOffset(""); got != kgo.NewOffset().AtStart() {
		t.Fatalf("empty offset = %+v, want AtStart", got)
	}
	if got := consumeResetOffset(OffsetResetLatest); got != kgo.NewOffset().AtEnd() {
		t.Fatalf("latest offset = %+v, want AtEnd", got)
	}
	if got := consumeResetOffset(OffsetResetNone); got != kgo.NoResetOffset() {
		t.Fatalf("none offset = %+v, want NoResetOffset", got)
	}
}

func TestKgoWarnLoggerForwardsWarnAndError(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	l := kgoWarnLogger{}
	if l.Level() != kgo.LogLevelWarn {
		t.Fatalf("Level() = %v, want LogLevelWarn", l.Level())
	}

	l.Log(kgo.LogLevelInfo, "ignored info", "k", "v")
	if buf.Len() != 0 {
		t.Fatalf("expected info log to be ignored, got %q", buf.String())
	}

	l.Log(kgo.LogLevelWarn, "offset reset triggered", "topic", "t1")
	l.Log(kgo.LogLevelError, "fetch failed", "err", "boom")

	out := buf.String()
	if !strings.Contains(out, "level=WARN") || !strings.Contains(out, "offset reset triggered") {
		t.Fatalf("missing warn log in %q", out)
	}
	if !strings.Contains(out, "level=ERROR") || !strings.Contains(out, "fetch failed") {
		t.Fatalf("missing error log in %q", out)
	}
}

func TestNewRecordSourceAcceptsAllOffsetResetPolicies(t *testing.T) {
	for _, policy := range []string{"", OffsetResetEarliest, OffsetResetLatest, OffsetResetNone} {
		cfg, err := (KafkaConfig{
			Brokers:           []string{"127.0.0.1:9092"},
			Topic:             "test-topic",
			Group:             "test-group",
			OffsetResetPolicy: policy,
		}).normalized()
		if err != nil {
			t.Fatalf("normalized(policy=%q) error = %v", policy, err)
		}
		src, err := newRecordSource(cfg, func() {})
		if err != nil {
			t.Fatalf("newRecordSource(policy=%q) error = %v", policy, err)
		}
		if src == nil {
			t.Fatalf("newRecordSource(policy=%q) returned nil", policy)
		}
		src.CloseAllowingRebalance()
	}
}
