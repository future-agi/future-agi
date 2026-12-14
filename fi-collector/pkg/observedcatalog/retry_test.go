package observedcatalog

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/twmb/franz-go/pkg/kerr"
	"github.com/twmb/franz-go/pkg/kgo"
)

// Cancel at group release: the failed source must be discarded before the
// retry wait, not polled again at its already advanced cursor.
type interruptedSource struct {
	sourceStub
	cancel context.CancelFunc
	polls  int
}

func (s *interruptedSource) PollRecords(ctx context.Context, n int) kgo.Fetches {
	s.polls++
	return s.sourceStub.PollRecords(ctx, n)
}

func (s *interruptedSource) CloseAllowingRebalance() { s.cancel() }

func TestConsumerReleasesFailedSourceBeforeRetry(t *testing.T) {
	raw, err := Encode(testBatch(t))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name       string
		code       string
		commitErr  error
		wantRetry  bool
		wantCommit int
	}{
		// Topology resolves first, so 285 comes from the INSERT itself.
		{"quorum unavailable", "285", nil, true, 0},
		{"missing grant", "497", nil, false, 0},
		{"lost group generation", "", kerr.IllegalGeneration, true, 1},
		{"offset lost", "", kerr.OffsetOutOfRange, false, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			source := &interruptedSource{cancel: cancel, sourceStub: sourceStub{
				records: []*kgo.Record{{Topic: DefaultTopic, Value: raw}}, commitErr: tc.commitErr,
			}}
			var sink Sink = sinkFunc(func(context.Context, Batch) error { return nil })
			if tc.code != "" {
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if tc.wantRetry && strings.HasPrefix(r.URL.Query().Get("query"), "SELECT") {
						_, _ = w.Write([]byte(`{"engine":"AggregatingMergeTree"}` + "\n"))
						return
					}
					w.Header().Set("X-ClickHouse-Exception-Code", tc.code)
					w.WriteHeader(http.StatusInternalServerError)
				}))
				defer server.Close()
				sink, err = NewClickHouseSink(ClickHouseConfig{URL: server.URL, Database: "test"})
				if err != nil {
					t.Fatal(err)
				}
			}
			c := Consumer{source: source, sink: sink, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}}
			err := c.Run(ctx)
			if err == nil || errors.Is(err, context.Canceled) != tc.wantRetry || source.polls != 1 || source.commits != tc.wantCommit {
				t.Fatalf("Run: %v, polls=%d commit attempts=%d", err, source.polls, source.commits)
			}
		})
	}
}

// A replacement member that never returns: optionally it reports a completed
// (empty) group assignment first, as a healthy idle member does.
type stalledSource struct {
	sourceStub
	onJoined func()
	polls    atomic.Int32
}

func (s *stalledSource) PollRecords(ctx context.Context, _ int) kgo.Fetches {
	s.polls.Add(1)
	if s.onJoined != nil {
		s.onJoined()
	}
	<-ctx.Done()
	return kgo.NewErrFetch(ctx.Err())
}

func TestConsumerBoundsRecoveryPollByRetryWindow(t *testing.T) {
	raw, err := Encode(testBatch(t))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name   string
		joined bool
	}{
		{"rejoin never completes", false},
		{"rejoined and idle", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
			defer cancel()
			replacement := &stalledSource{}
			c := Consumer{
				source: &sourceStub{records: []*kgo.Record{{Topic: DefaultTopic, Value: raw}}, commitErr: kerr.IllegalGeneration},
				sink:   sinkFunc(func(context.Context, Batch) error { return nil }),
				cfg:    KafkaConfig{Topic: DefaultTopic, Timeout: time.Second},
				newSource: func(_ KafkaConfig, onJoined func()) (RecordSource, error) {
					if tc.joined {
						replacement.onJoined = onJoined
					}
					return replacement, nil
				},
				retryCeiling: 2500 * time.Millisecond,
			}
			start := time.Now()
			err := c.Run(ctx)
			elapsed := time.Since(start)
			if tc.joined {
				// Recovered: the window no longer applies, so only shutdown ends Run.
				if !errors.Is(err, context.DeadlineExceeded) || replacement.polls.Load() < 2 {
					t.Fatalf("Run: %v after %s, polls=%d", err, elapsed, replacement.polls.Load())
				}
				return
			}
			if !errors.Is(err, errRecoveryPoll) || !strings.Contains(err.Error(), "retry window expired") ||
				ctx.Err() != nil || elapsed > 4*time.Second || replacement.polls.Load() != 1 {
				t.Fatalf("Run: %v after %s, polls=%d", err, elapsed, replacement.polls.Load())
			}
		})
	}
}

func TestConsumerAdjustsPollSizeAcrossWorkTimeout(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		raw := keyRecordValue(t, "a", 501)
		var records []*kgo.Record
		for i := range 16 {
			records = append(records, &kgo.Record{Topic: DefaultTopic, Offset: int64(i), Value: raw})
		}
		first := &sourceStub{records: records}
		replacement := &sourceStub{}
		var limits []int
		replacement.onRelease = func() {
			limits = append(limits, replacement.limit)
			replacement.records = records[replacement.attempted[0].Offset:]
			if replacement.allowed == 2 {
				cancel()
			}
		}
		c := Consumer{
			source:     first,
			cfg:        KafkaConfig{Topic: DefaultTopic, Timeout: time.Second},
			pollLimit:  4,
			workBudget: 10 * time.Millisecond,
			sink: sinkFunc(func(work context.Context, _ Batch) error {
				if first.allowed == 0 {
					select {
					case <-work.Done():
						return work.Err()
					case <-time.After(3 * time.Millisecond):
					}
				}
				return nil
			}),
			newSource: func(KafkaConfig, func()) (RecordSource, error) {
				replacement.records = records[first.attempted[0].Offset:]
				return replacement, nil
			},
		}
		err := c.Run(ctx)
		if !errors.Is(err, context.Canceled) || first.commits != 3 || first.attempted[0].Offset != 3 || len(limits) != 2 ||
			limits[0] < 1 || limits[0] >= first.limit || limits[1] <= limits[0] || limits[1] > 32 || replacement.commits != limits[0]+limits[1] {
			t.Fatalf("expected a smaller recovery poll and growth after a timely commit, initial=%d next=%v: %v", first.limit, limits, err)
		}
	})
}

func TestConsumerSizesRecoveryPollByQuorumDeadline(t *testing.T) {
	for _, tc := range []struct {
		name         string
		tableTimeout time.Duration
		wantLimit    int
	}{
		{"poll deadline", time.Second, 1},
		{"table deadline", 500 * time.Microsecond, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				sink, err := NewClickHouseSink(ClickHouseConfig{URL: "https://clickhouse.invalid", Database: "test", Timeout: tc.tableTimeout})
				if err != nil {
					t.Fatal(err)
				}
				sink.client.Transport = insertRejectingTransport{errors.New("expected only a topology query")}
				raw := keyRecordValue(t, "a", 1)
				first := &sourceStub{records: []*kgo.Record{{Topic: DefaultTopic, Value: raw}, {Topic: DefaultTopic, Offset: 1, Value: raw}}}
				replacement := &sourceStub{onRelease: cancel}
				c := Consumer{
					source:     first,
					cfg:        KafkaConfig{Topic: DefaultTopic, Timeout: time.Second},
					pollLimit:  2,
					workBudget: 3 * time.Millisecond,
					sink: sinkFunc(func(work context.Context, batch Batch) error {
						time.Sleep(2 * time.Millisecond)
						err := sink.Insert(work, batch)
						var quorum insufficientQuorumBudget
						if !errors.As(err, &quorum) || work.Err() != nil {
							t.Fatalf("expected a quorum budget error during a live poll: insert=%v work=%v", err, work.Err())
						}
						return err
					}),
					newSource: func(KafkaConfig, func()) (RecordSource, error) { return replacement, nil },
				}
				if err := c.Run(ctx); !errors.Is(err, context.Canceled) || first.commits != 0 || replacement.limit != tc.wantLimit {
					t.Fatalf("expected recovery poll limit %d, got %d; commits=%d err=%v", tc.wantLimit, replacement.limit, first.commits, err)
				}
			})
		})
	}
}

func TestConsumerRunRenewsRetryWindowAfterConfirmedPrefix(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		var records []*kgo.Record
		for i, key := range []string{"a", "b", "c"} {
			records = append(records, &kgo.Record{Topic: DefaultTopic, Offset: int64(10 + i), Value: keyRecordValue(t, key, 501)})
		}
		first := &sourceStub{records: records[:1], commitErr: kerr.IllegalGeneration}
		second := &sourceStub{records: records}
		third := &sourceStub{records: records[1:], onRelease: cancel}
		var writes []string
		members := 1
		oldDeadline := time.Now().Add(2 * time.Second)
		c := Consumer{
			source:       first,
			cfg:          KafkaConfig{Topic: DefaultTopic, Timeout: time.Second},
			retryCeiling: 2 * time.Second,
			sink: sinkFunc(func(_ context.Context, rows Batch) error {
				key := rows.Keys[0].AttributeKey
				writes = append(writes, key)
				if members == 2 {
					switch key {
					case "a":
						time.Sleep(time.Until(oldDeadline.Add(-100 * time.Millisecond)))
					case "b":
						if second.commits != 1 || second.attempted[0].Offset != 11 {
							t.Fatal("expected the first batch confirmed before the second write")
						}
						second.commitErr = kerr.IllegalGeneration
					default:
						t.Fatal("expected later writes on the next group member")
					}
				}
				return nil
			}),
			newSource: func(KafkaConfig, func()) (RecordSource, error) {
				members++
				switch members {
				case 2:
					return second, nil
				case 3:
					return third, nil
				default:
					return nil, errors.New("expected two replacement members")
				}
			},
		}
		err := c.Run(ctx)
		if !errors.Is(err, context.Canceled) || second.commits != 2 || second.attempted[0].Offset != 12 ||
			third.commits != 2 || third.attempted[0].Offset != 13 || c.processedRecords != 3 || !slices.Equal(writes, []string{"a", "a", "b", "b", "c"}) {
			t.Fatalf("expected replay starting at the second batch, writes=%v confirmed=%d: %v", writes, c.processedRecords, err)
		}
	})
}

func TestTransportFailureRetriesTimeouts(t *testing.T) {
	var transient transientFailure
	if err := transportFailure(context.DeadlineExceeded, "request failed"); !errors.As(err, &transient) {
		t.Fatalf("timeout not retried: %v", err)
	}
}
