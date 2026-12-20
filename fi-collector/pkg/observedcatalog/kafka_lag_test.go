package observedcatalog

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"maps"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/twmb/franz-go/pkg/kgo"
)

var lagNow = time.Date(2026, 12, 11, 12, 0, 0, 0, time.UTC)

// lagSource reports a fixed high watermark per partition with every poll.
type lagSource struct {
	sourceStub
	highWatermarks map[int32]int64
}

func (s *lagSource) PollRecords(ctx context.Context, limit int) kgo.Fetches {
	fetches := s.sourceStub.PollRecords(ctx, limit)
	for i := range fetches {
		for j := range fetches[i].Topics {
			partitions := fetches[i].Topics[j].Partitions
			for k := range partitions {
				partitions[k].HighWatermark = s.highWatermarks[partitions[k].Partition]
			}
		}
	}
	return fetches
}

type lagLine struct {
	Msg              string  `json:"msg"`
	Topic            string  `json:"topic"`
	Partitions       int     `json:"partitions"`
	MaxLagRecords    int64   `json:"max_lag_records"`
	MaxLagSeconds    float64 `json:"max_lag_seconds"`
	RetentionSeconds float64 `json:"retention_seconds"`
	Ratio            float64 `json:"lag_retention_ratio"`
	MaxLagBytesEst   float64 `json:"max_lag_bytes_est"`
	RetentionBytes   int64   `json:"retention_bytes"`
	BytesRatio       float64 `json:"lag_retention_bytes_ratio"`
	SecondsSincePoll float64 `json:"seconds_since_last_poll"`
}

// syncBuffer lets a test read log output while a ticker goroutine writes it.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// captureLagLines routes the default logger to a buffer for one test.
func captureLagLines(t *testing.T) func() []lagLine {
	t.Helper()
	out := new(syncBuffer)
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(out, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return func() []lagLine {
		var lines []lagLine
		for _, raw := range strings.Split(strings.TrimSpace(out.String()), "\n") {
			var line lagLine
			if err := json.Unmarshal([]byte(raw), &line); err != nil {
				continue
			}
			if line.Msg == "observed catalog consumer lag" {
				lines = append(lines, line)
			}
		}
		return lines
	}
}

// newLagConsumer reports on every poll; a nil now selects the real clock.
func newLagConsumer(source RecordSource, retention time.Duration, now *time.Time) *Consumer {
	c := &Consumer{
		source:       source,
		cfg:          KafkaConfig{Topic: DefaultTopic, Timeout: time.Second, Retention: retention},
		sink:         sinkFunc(func(context.Context, Batch) error { return nil }),
		lagReporting: true,
	}
	if now != nil {
		c.lagClock = func() time.Time { return *now }
	}
	return c
}

func TestConsumerReportsLagFromCommittedOffsets(t *testing.T) {
	lines := captureLagLines(t)
	raw := keyRecordValue(t, "a", 1)
	source := &lagSource{
		sourceStub: sourceStub{records: []*kgo.Record{
			{Topic: DefaultTopic, Partition: 2, Offset: 10, Value: raw, Timestamp: lagNow.Add(-100 * time.Second)},
			{Topic: DefaultTopic, Partition: 2, Offset: 11, Value: raw, Timestamp: lagNow.Add(-90 * time.Second)},
			{Topic: DefaultTopic, Partition: 2, Offset: 12, Value: raw, Timestamp: lagNow.Add(-80 * time.Second)},
			{Topic: DefaultTopic, Partition: 5, Offset: 0, Value: raw, Timestamp: lagNow.Add(-500 * time.Second)},
			{Topic: DefaultTopic, Partition: 5, Offset: 1, Value: raw, Timestamp: lagNow.Add(-5 * time.Second)},
		}},
		highWatermarks: map[int32]int64{2: 40, 5: 100},
	}
	now := lagNow
	consumer := newLagConsumer(source, 0, &now)
	if err := consumer.processOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	got := lines()
	// Partition 2: 40-13 records behind, last committed record 80s old.
	// Partition 5: 100-2 records behind, last committed record 5s old.
	if len(got) != 1 || got[0].Topic != DefaultTopic || got[0].Partitions != 2 ||
		got[0].MaxLagRecords != 98 || got[0].MaxLagSeconds != 80 {
		t.Fatalf("expected one lag line for both partitions, got %+v", got)
	}
	if !maps.Equal(source.attempted, map[int32]kgo.EpochOffset{2: {Offset: 13}, 5: {Offset: 2}}) {
		t.Fatalf("expected both partitions committed past their last record, got %v", source.attempted)
	}
}

func TestConsumerReportsCaughtUpPartitionAsZero(t *testing.T) {
	lines := captureLagLines(t)
	raw := keyRecordValue(t, "a", 1)
	source := &lagSource{
		sourceStub: sourceStub{records: []*kgo.Record{
			{Topic: DefaultTopic, Partition: 1, Offset: 6, Value: raw, Timestamp: lagNow.Add(-time.Hour)},
		}},
		highWatermarks: map[int32]int64{1: 7},
	}
	now := lagNow
	consumer := newLagConsumer(source, 0, &now)
	if err := consumer.processOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	got := lines()
	if len(got) != 1 || got[0].Partitions != 1 || got[0].MaxLagRecords != 0 || got[0].MaxLagSeconds != 0 {
		t.Fatalf("expected zero lag for a caught-up partition, got %+v", got)
	}
}

func TestConsumerReportsLagOnEmptyPollsAtMostOncePerInterval(t *testing.T) {
	lines := captureLagLines(t)
	now := lagNow
	consumer := newLagConsumer(&sourceStub{}, 0, &now)
	consumer.lagInterval = time.Minute
	poll := func() {
		t.Helper()
		if err := consumer.processOnce(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	poll()
	if got := lines(); len(got) != 1 || got[0].Partitions != 0 || got[0].MaxLagRecords != 0 {
		t.Fatalf("expected an idle consumer to report, got %+v", got)
	}
	now = now.Add(59 * time.Second)
	poll()
	if got := lines(); len(got) != 1 {
		t.Fatalf("expected the interval to throttle a second line, got %+v", got)
	}
	now = now.Add(time.Second)
	poll()
	if got := lines(); len(got) != 2 {
		t.Fatalf("expected a line once the interval elapsed, got %+v", got)
	}
}

func TestConsumerLagRetentionRatio(t *testing.T) {
	for _, tc := range []struct {
		name      string
		retention time.Duration
		want      float64
	}{
		{"configured", 1000 * time.Second, 0.25},
		{"unknown", 0, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lines := captureLagLines(t)
			raw := keyRecordValue(t, "a", 1)
			source := &lagSource{
				sourceStub: sourceStub{records: []*kgo.Record{
					{Topic: DefaultTopic, Partition: 0, Offset: 4, Value: raw, Timestamp: lagNow.Add(-250 * time.Second)},
				}},
				highWatermarks: map[int32]int64{0: 10},
			}
			now := lagNow
			consumer := newLagConsumer(source, tc.retention, &now)
			if err := consumer.processOnce(context.Background()); err != nil {
				t.Fatal(err)
			}
			got := lines()
			if len(got) != 1 || got[0].MaxLagSeconds != 250 || got[0].RetentionSeconds != tc.retention.Seconds() || got[0].Ratio != tc.want {
				t.Fatalf("expected ratio %v, got %+v", tc.want, got)
			}
		})
	}
}

func TestConsumerLagStaysAtLastCommittedOffsetAfterSinkFailure(t *testing.T) {
	lines := captureLagLines(t)
	raw := keyRecordValue(t, "a", MaxRecordRows/2+1)
	small := keyRecordValue(t, "b", 1)
	source := &lagSource{
		sourceStub: sourceStub{records: []*kgo.Record{
			{Topic: DefaultTopic, Partition: 3, Offset: 10, Value: raw, Timestamp: lagNow.Add(-60 * time.Second)},
			{Topic: DefaultTopic, Partition: 3, Offset: 11, Value: raw, Timestamp: lagNow.Add(-30 * time.Second)},
			{Topic: DefaultTopic, Partition: 3, Offset: 12, Value: small, Timestamp: lagNow.Add(-10 * time.Second)},
		}},
		highWatermarks: map[int32]int64{3: 30},
	}
	now := lagNow
	consumer := newLagConsumer(source, 0, &now)
	unavailable := errors.New("insert not confirmed")
	writes := 0
	consumer.sink = sinkFunc(func(context.Context, Batch) error {
		writes++
		if writes == 2 {
			return transientFailure{unavailable}
		}
		return nil
	})
	err := consumer.processOnce(context.Background())
	if !errors.Is(err, unavailable) || writes != 2 || source.commits != 1 ||
		!maps.Equal(source.attempted, map[int32]kgo.EpochOffset{3: {Offset: 11}}) {
		t.Fatalf("expected a commit of only the written prefix: err=%v writes=%d commits=%d", err, writes, source.commits)
	}
	consumer.lagMu.Lock()
	partitions, records, seconds, bytesEst := consumer.lagSummary(now)
	consumer.lagMu.Unlock()
	if partitions != 1 || records != 19 || seconds != 60 || bytesEst != float64(19*len(raw)) {
		t.Fatalf("expected lag from offset 11 and the timestamp/size of record 10, got %d partitions, %d records, %vs, %v bytes", partitions, records, seconds, bytesEst)
	}
	if got := lines(); len(got) != 0 {
		t.Fatalf("expected no lag line from a failed poll, got %+v", got)
	}
}

// idleLagSource returns one poll of records, then blocks like an idle topic
// until the context ends.
type idleLagSource struct {
	lagSource
	polled bool
}

func (s *idleLagSource) PollRecords(ctx context.Context, limit int) kgo.Fetches {
	if s.polled {
		<-ctx.Done()
		return kgo.NewErrFetch(ctx.Err())
	}
	s.polled = true
	return s.lagSource.PollRecords(ctx, limit)
}

func TestConsumerLagTickerReportsWhilePollBlocks(t *testing.T) {
	lines := captureLagLines(t)
	raw := keyRecordValue(t, "a", 1)
	source := &idleLagSource{lagSource: lagSource{
		sourceStub: sourceStub{records: []*kgo.Record{
			{Topic: DefaultTopic, Partition: 0, Offset: 12, Value: raw, Timestamp: time.Now().Add(-time.Minute)},
		}},
		highWatermarks: map[int32]int64{0: 40},
	}}
	consumer := newLagConsumer(source, 0, nil)
	consumer.lagInterval = 10 * time.Millisecond
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- consumer.Run(ctx) }()
	// The poll-driven line is the first; the poll then blocks, so any further
	// line comes from the ticker.
	for len(lines()) < 2 {
		select {
		case <-ctx.Done():
			t.Fatalf("expected the ticker to report while the poll blocks, got %+v", lines())
		case <-time.After(5 * time.Millisecond):
		}
	}
	cancel()
	if err := <-done; !errors.Is(err, context.Canceled) && !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	for _, line := range lines() {
		if line.Partitions != 1 || line.MaxLagRecords != 27 || line.MaxLagSeconds < 60 || line.SecondsSincePoll < 0 {
			t.Fatalf("expected the last committed lag on every line, got %+v", line)
		}
	}
}

func TestConsumerLagTickerStopsWithContext(t *testing.T) {
	lines := captureLagLines(t)
	consumer := newLagConsumer(&sourceStub{}, 0, nil)
	consumer.lagInterval = 10 * time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stop := consumer.startLagTicker(ctx)
	for len(lines()) < 1 {
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	stopped := make(chan struct{})
	go func() {
		stop()
		close(stopped)
	}()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the lag ticker kept running after its context ended")
	}
	count := len(lines())
	time.Sleep(50 * time.Millisecond)
	if got := len(lines()); got != count {
		t.Fatalf("expected no lines after the ticker stopped, got %d more", got-count)
	}
}

func TestKafkaConfigReadsRetentionFromEnv(t *testing.T) {
	read := func(value string) (KafkaConfig, error) {
		return KafkaConfigFromEnv(func(key string) string {
			switch key {
			case "FI_OBSERVED_CATALOG_KAFKA_BROKERS":
				return "localhost:9092"
			case "FI_OBSERVED_CATALOG_KAFKA_RETENTION_MS":
				return value
			}
			return ""
		})
	}
	for value, want := range map[string]time.Duration{"": 0, "0": 0, "-1": 0, "259200000": 72 * time.Hour} {
		if cfg, err := read(value); err != nil || cfg.Retention != want {
			t.Fatalf("retention %q: got %v, %v; want %v", value, cfg.Retention, err, want)
		}
	}
	for _, value := range []string{"abc", "-2", "1.5", "72h", "2000000000000"} {
		if _, err := read(value); err == nil {
			t.Fatalf("retention %q was accepted", value)
		}
	}
}

func TestConsumerLagBytesEstimateAndRetentionRatio(t *testing.T) {
	small := keyRecordValue(t, "s", 1)
	large := keyRecordValue(t, "l", 20)
	// Partition 0: 2 committed records (small + large), lag 10 -> 10 * mean(small, large).
	// Partition 1: 1 committed record (small), lag 12 -> 12 * len(small).
	// Partition 0 dominates max_lag_bytes_est even though Partition 1 has more lag records.
	wantEst := float64(10) * (float64(len(small)+len(large)) / 2)
	for _, tc := range []struct {
		name           string
		retentionBytes int64
		wantRatio      float64
	}{
		{"configured", int64(wantEst * 4), 0.25},
		{"unknown", 0, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lines := captureLagLines(t)
			source := &lagSource{
				sourceStub: sourceStub{records: []*kgo.Record{
					{Topic: DefaultTopic, Partition: 0, Offset: 0, Value: small, Timestamp: lagNow.Add(-20 * time.Second)},
					{Topic: DefaultTopic, Partition: 0, Offset: 1, Value: large, Timestamp: lagNow.Add(-10 * time.Second)},
					{Topic: DefaultTopic, Partition: 1, Offset: 0, Value: small, Timestamp: lagNow.Add(-5 * time.Second)},
				}},
				highWatermarks: map[int32]int64{0: 12, 1: 13},
			}
			now := lagNow
			consumer := newLagConsumer(source, 0, &now)
			consumer.cfg.RetentionBytes = tc.retentionBytes
			if err := consumer.processOnce(context.Background()); err != nil {
				t.Fatal(err)
			}
			got := lines()
			if len(got) != 1 || got[0].MaxLagRecords != 12 ||
				got[0].MaxLagBytesEst != wantEst ||
				got[0].RetentionBytes != tc.retentionBytes ||
				got[0].BytesRatio != tc.wantRatio {
				t.Fatalf("expected bytes est %v / ratio %v, got %+v", wantEst, tc.wantRatio, got)
			}
		})
	}
}

func TestKafkaConfigReadsRetentionBytesFromEnv(t *testing.T) {
	read := func(value string) (KafkaConfig, error) {
		return KafkaConfigFromEnv(func(key string) string {
			switch key {
			case "FI_OBSERVED_CATALOG_KAFKA_BROKERS":
				return "localhost:9092"
			case "FI_OBSERVED_CATALOG_KAFKA_RETENTION_BYTES":
				return value
			}
			return ""
		})
	}
	for value, want := range map[string]int64{"": 0, "0": 0, "-1": 0, "3221225472": 3221225472} {
		if cfg, err := read(value); err != nil || cfg.RetentionBytes != want {
			t.Fatalf("retention bytes %q: got %v, %v; want %v", value, cfg.RetentionBytes, err, want)
		}
	}
	for _, value := range []string{"abc", "-2", "1.5", "3GiB"} {
		if _, err := read(value); err == nil {
			t.Fatalf("retention bytes %q was accepted", value)
		}
	}
}
