package observedcatalog

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/twmb/franz-go/pkg/kerr"
	"github.com/twmb/franz-go/pkg/kgo"
)

func TestConsumerCommitsHighestOffsetsAfterBatchWrite(t *testing.T) {
	base := testBatch(t)
	records := []*kgo.Record{
		{Topic: DefaultTopic, Partition: 2, Offset: 4},
		{Topic: DefaultTopic, Partition: 2, Offset: 8},
		{Topic: DefaultTopic, Partition: 7, Offset: 0},
		{Topic: DefaultTopic, Partition: 7, Offset: 1},
	}
	var want Batch
	for i, record := range records {
		rows := Batch{Keys: base.Keys[i : i+1], Values: base.Values[i : i+1]}
		raw, err := Encode(rows)
		if err != nil {
			t.Fatal(err)
		}
		record.Value = raw
		want.Keys = append(want.Keys, rows.Keys...)
		want.Values = append(want.Values, rows.Values...)
	}
	source := &sourceStub{records: records}
	writes := 0
	consumer := Consumer{source: source, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}, sink: sinkFunc(func(_ context.Context, got Batch) error {
		writes++
		if source.commits != 0 || source.allowed != 0 || !reflect.DeepEqual(got, want) {
			t.Fatal("expected all rows in fetch order before commit and rebalance")
		}
		return nil
	})}
	if err := consumer.processOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	if writes != 1 || source.commits != 1 || source.allowed != 1 || len(source.attempted) != 2 ||
		!slices.Contains(source.attempted, records[1]) || !slices.Contains(source.attempted, records[3]) {
		t.Fatal("expected one write followed by one commit of both partitions' highest records")
	}
}

func keyRecordValue(t *testing.T, key string, count int) []byte {
	t.Helper()
	row := testBatch(t).Keys[0]
	row.AttributeKey, row.KeyFolded = key, key
	rows := Batch{Keys: make([]KeyRow, count)}
	for i := range rows.Keys {
		rows.Keys[i] = row
	}
	raw, err := Encode(rows)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func TestConsumerBoundsRecordsPerPoll(t *testing.T) {
	raw := keyRecordValue(t, "a", 1)
	source := &sourceStub{records: make([]*kgo.Record, maxPollRecords+1)}
	for i := range source.records {
		source.records[i] = &kgo.Record{Topic: DefaultTopic, Offset: int64(i), Value: raw}
	}
	consumer := Consumer{source: source, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}, sink: sinkFunc(func(_ context.Context, rows Batch) error {
		if len(rows.Keys) != maxPollRecords {
			t.Fatalf("expected a full poll, got %d rows", len(rows.Keys))
		}
		return nil
	})}
	if err := consumer.processOnce(context.Background()); err != nil || source.commits != 1 ||
		len(source.attempted) != 1 || source.attempted[0] != source.records[maxPollRecords-1] {
		t.Fatal("expected a commit up to the poll limit", err)
	}
}

func TestConsumerValidatesWholePollBeforeAnyWrite(t *testing.T) {
	full := keyRecordValue(t, "a", MaxRecordRows)
	small := keyRecordValue(t, "b", 1)
	source := &sourceStub{records: []*kgo.Record{
		{Topic: DefaultTopic, Partition: 3, Offset: 15, Value: full},
		{Topic: DefaultTopic, Partition: 3, Offset: 16, Value: small},
		{Topic: DefaultTopic, Partition: 3, Offset: 17, Value: []byte(`{}`)},
		{Topic: DefaultTopic, Partition: 3, Offset: 18, Value: small},
	}}
	consumer := Consumer{source: source, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}, sink: sinkFunc(func(context.Context, Batch) error {
		t.Fatal("write attempted before all records passed validation")
		return nil
	})}
	err := consumer.processOnce(context.Background())
	var transient transientFailure
	if err == nil || !strings.Contains(err.Error(), "poison record partition=3 offset=17") || errors.As(err, &transient) || source.commits != 0 || source.allowed != 1 {
		t.Fatalf("expected terminal record coordinates without a commit: err=%v commits=%d releases=%d", err, source.commits, source.allowed)
	}
}

func TestConsumerCommitsOnlyWrittenBatches(t *testing.T) {
	for _, tc := range []struct {
		name  string
		key   string
		count int
	}{
		{"row limit", "a", MaxRecordRows/2 + 1},
		{"byte limit", strings.Repeat("a", MaxKeyBytes), 40},
	} {
		t.Run(tc.name, func(t *testing.T) {
			raw := keyRecordValue(t, tc.key, tc.count)
			small := keyRecordValue(t, "b", 1)
			source := &sourceStub{records: []*kgo.Record{
				{Topic: DefaultTopic, Partition: 3, Offset: 10, Value: raw},
				{Topic: DefaultTopic, Partition: 3, Offset: 11, Value: raw},
				{Topic: DefaultTopic, Partition: 3, Offset: 12, Value: small},
			}}
			writes := 0
			unavailable := errors.New("insert not confirmed")
			consumer := Consumer{source: source, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}, sink: sinkFunc(func(_ context.Context, rows Batch) error {
				writes++
				if writes == 1 {
					if len(rows.Keys) != tc.count || source.commits != 0 {
						t.Fatal("expected the first record in its own batch")
					}
					return nil
				}
				if len(rows.Keys) != tc.count+1 || source.commits != 1 || source.allowed != 0 {
					t.Fatal("expected the remaining records after the first commit")
				}
				return transientFailure{unavailable}
			})}
			err := consumer.processOnce(context.Background())
			var transient transientFailure
			if !errors.Is(err, unavailable) || !errors.As(err, &transient) || writes != 2 || source.commits != 1 ||
				!slices.Equal(source.attempted, source.records[:1]) || source.allowed != 1 {
				t.Fatalf("expected a retry from the written prefix: err=%v writes=%d commits=%d releases=%d", err, writes, source.commits, source.allowed)
			}
		})
	}
}

func TestConsumerReportsOnlyConfirmedOffsets(t *testing.T) {
	var jsonOut, textOut bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewMultiHandler(
		slog.NewJSONHandler(&jsonOut, nil),
		slog.NewTextHandler(&textOut, nil),
	)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	raw := keyRecordValue(t, "a", 1)
	source := &sourceStub{records: []*kgo.Record{{Topic: DefaultTopic, Partition: 2, Offset: 20, Value: raw}}}
	consumer := Consumer{source: source, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}, sink: sinkFunc(func(context.Context, Batch) error { return nil })}
	consumer.committedBatches, consumer.processedRecords = consumerProgressInterval-2, 1000
	if err := consumer.processOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	source.records = []*kgo.Record{{Topic: DefaultTopic, Partition: 3, Offset: 30, Value: raw}, {Topic: DefaultTopic, Partition: 3, Offset: 31, Value: raw}}
	source.commitErr = kerr.IllegalGeneration
	if err := consumer.processOnce(context.Background()); !errors.Is(err, source.commitErr) || jsonOut.Len() != 0 || textOut.Len() != 0 {
		t.Fatal("expected no progress report before the commit is confirmed", err)
	}
	consumer.source = &sourceStub{records: source.records}
	if err := consumer.processOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	var progress struct {
		Level   string          `json:"level"`
		Batches int             `json:"batches"`
		Records int             `json:"records"`
		Offsets map[int32]int64 `json:"committed_offsets"`
	}
	fields := strings.Fields(textOut.String())
	for _, want := range []string{"committed_offsets.2=21", "committed_offsets.3=32"} {
		if !slices.Contains(fields, want) {
			t.Errorf("expected text progress field %q in %q", want, textOut.String())
		}
	}
	if err := json.Unmarshal(jsonOut.Bytes(), &progress); err != nil {
		t.Fatal(err)
	}
	if progress.Level != "INFO" || progress.Batches != consumerProgressInterval || progress.Records != 1003 ||
		!reflect.DeepEqual(progress.Offsets, map[int32]int64{2: 21, 3: 32}) {
		t.Fatalf("unexpected consumer progress: %+v", progress)
	}
}
