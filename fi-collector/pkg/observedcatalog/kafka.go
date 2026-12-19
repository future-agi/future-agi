package observedcatalog

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math/rand/v2"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/twmb/franz-go/pkg/kerr"
	"github.com/twmb/franz-go/pkg/kgo"
	"github.com/twmb/franz-go/pkg/kmsg"
)

type Publisher interface {
	Publish(context.Context, Batch) error
}
type Sink interface {
	Insert(context.Context, Batch) error
}

// KafkaConfig describes the topic and group. Retention is the topic's
// retention.ms as a duration and RetentionBytes is retention.bytes, used only
// to express consumer lag as a share of retention; zero means unknown.
const (
	OffsetResetEarliest = "earliest"
	OffsetResetLatest   = "latest"
	OffsetResetNone     = "none"
)

type KafkaConfig struct {
	Brokers           []string
	Topic             string
	Group             string
	ClientID          string
	Timeout           time.Duration
	Retention         time.Duration
	RetentionBytes    int64
	OffsetResetPolicy string `yaml:"offset_reset_policy"`
}

func (c KafkaConfig) normalized() (KafkaConfig, error) {
	if c.Topic == "" {
		c.Topic = DefaultTopic
	}
	if c.Group == "" {
		c.Group = DefaultGroup
	}
	if c.ClientID == "" {
		c.ClientID = "fi-observed-catalog"
	}
	if c.Timeout == 0 {
		c.Timeout = 10 * time.Second
	}
	if !validTopic(c.Topic) || c.Group == "" || len(c.Group) > 255 || strings.TrimSpace(c.Group) != c.Group || strings.ContainsAny(c.Group, "\n\r\t\x00") {
		return c, errors.New("observedcatalog: invalid Kafka topic or group")
	}
	if len(c.Brokers) == 0 || len(c.Brokers) > 16 || c.Timeout <= 0 || c.Timeout > 30*time.Second {
		return c, errors.New("observedcatalog: invalid Kafka brokers or timeout")
	}
	for _, broker := range c.Brokers {
		if broker == "" || len(broker) > 255 || strings.TrimSpace(broker) != broker || strings.ContainsAny(broker, "/\n\r\t") {
			return c, errors.New("observedcatalog: invalid Kafka broker")
		}
	}
	if len(c.ClientID) > 255 || strings.TrimSpace(c.ClientID) != c.ClientID {
		return c, errors.New("observedcatalog: invalid Kafka client ID")
	}
	if c.Retention < 0 || c.RetentionBytes < 0 {
		return c, errors.New("observedcatalog: invalid Kafka retention")
	}
	c.OffsetResetPolicy = strings.ToLower(strings.TrimSpace(c.OffsetResetPolicy))
	if c.OffsetResetPolicy == "" {
		c.OffsetResetPolicy = OffsetResetEarliest
	}
	switch c.OffsetResetPolicy {
	case OffsetResetEarliest, OffsetResetLatest, OffsetResetNone:
	default:
		return KafkaConfig{}, fmt.Errorf("observedcatalog: invalid offset_reset_policy %q: must be one of earliest, latest, none", c.OffsetResetPolicy)
	}
	return c, nil
}

func validTopic(topic string) bool {
	if topic == "" || len(topic) > 249 || topic == "." || topic == ".." {
		return false
	}
	for _, c := range topic {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '.' || c == '_' || c == '-') {
			return false
		}
	}
	return true
}

type Producer struct {
	client *kgo.Client
	cfg    KafkaConfig
}

func NewProducer(cfg KafkaConfig) (*Producer, error) {
	cfg, err := cfg.normalized()
	if err != nil {
		return nil, err
	}
	client, err := kgo.NewClient(kgo.SeedBrokers(cfg.Brokers...), kgo.ClientID(cfg.ClientID), kgo.RequiredAcks(kgo.AllISRAcks()), kgo.RecordDeliveryTimeout(cfg.Timeout), kgo.MaxBufferedRecords(8), kgo.MaxBufferedBytes(8*MaxRecordBytes), kgo.ProducerBatchMaxBytes(MaxRecordBytes+1024))
	if err != nil {
		return nil, err
	}
	return &Producer{client: client, cfg: cfg}, nil
}

// Publish acknowledges every chunk before returning. If a later chunk fails,
// callers must retry the batch; repeated earlier chunks are harmless.
func (p *Producer) Publish(ctx context.Context, batch Batch) error {
	chunks, err := Chunk(batch)
	if err != nil {
		return err
	}
	for _, chunk := range chunks {
		raw, err := Encode(chunk)
		if err != nil {
			return err
		}
		call, cancel := context.WithTimeout(ctx, p.cfg.Timeout)
		err = p.client.ProduceSync(call, &kgo.Record{Topic: p.cfg.Topic, Value: raw}).FirstErr()
		cancel()
		if err != nil {
			return errors.New("observedcatalog: Kafka publication failed; retained for retry")
		}
	}
	return nil
}

func (p *Producer) Close() {
	if p != nil && p.client != nil {
		p.client.Close()
	}
}

// RecordSource is the ordinary manual-commit seam, also used by fault tests.
type RecordSource interface {
	PollRecords(context.Context, int) kgo.Fetches
	CommitOffsetsSync(context.Context, map[string]map[int32]kgo.EpochOffset, func(*kgo.Client, *kmsg.OffsetCommitRequest, *kmsg.OffsetCommitResponse, error))
	AllowRebalance()
	CloseAllowingRebalance()
}

type Consumer struct {
	source RecordSource
	sink   Sink
	cfg    KafkaConfig
	// joined is set once the current source completes a group assignment.
	joined *atomic.Bool
	// Zero values select the Kafka client and the default retry and work budgets.
	newSource    func(cfg KafkaConfig, onJoined func()) (RecordSource, error)
	retryCeiling time.Duration
	workBudget   time.Duration
	pollLimit    int // retained across group rejoins

	processedRecords uint64
	committedBatches uint64
	committedOffsets map[int32]int64 // last confirmed next offset per partition in this reporting interval

	// NewConsumer enables lag reporting; lagInterval is the least spacing
	// between lag lines, lagClock (nil selects time.Now) supplies the current
	// time, and lag holds per-partition state since the last group join.
	// lastPoll is when the latest PollRecords returned. lagMu guards lag,
	// lastLagLine and lastPoll, which the poll loop and the lag ticker share.
	lagReporting bool
	lagInterval  time.Duration
	lagClock     func() time.Time
	lag          map[int32]*partitionLag
	lastLagLine  time.Time
	lastPoll     time.Time
	lagMu        sync.Mutex
}

// partitionLag is the reporting state of one partition: the high watermark of
// the latest poll, the next offset confirmed by a commit, the timestamp of the
// last confirmed record, and cumulative confirmed record counts and bytes.
type partitionLag struct {
	highWatermark    int64
	committed        int64
	committedAt      time.Time
	committedRecords uint64
	committedBytes   uint64
	hasHighWater     bool
	hasCommit        bool
}

// defaultLagInterval is the least spacing between consumer lag lines.
const defaultLagInterval = time.Minute

const (
	defaultRetryCeiling      = 2 * time.Hour
	consumerProgressInterval = 100
	// A poll holds at most 16 MiB of valid record values before sink batching.
	maxPollRecords = 32
)

// errRecoveryPoll means a poll after a rejoin reached the end of the retry
// window without returning a record or a dependency error.
var errRecoveryPoll = errors.New("observedcatalog: Kafka group rejoin did not complete")

func NewConsumer(cfg KafkaConfig, sink Sink) (*Consumer, error) {
	cfg, err := cfg.normalized()
	if err != nil {
		return nil, err
	}
	if sink == nil {
		return nil, errors.New("observedcatalog: sink required")
	}
	c := &Consumer{sink: sink, cfg: cfg, lagReporting: true, lagInterval: defaultLagInterval}
	if err := c.openSource(); err != nil {
		return nil, err
	}
	return c, nil
}

// openSource creates a group member whose completed assignment is tracked
// separately from any earlier member.
func (c *Consumer) openSource() error {
	factory := c.newSource
	if factory == nil {
		factory = newRecordSource
	}
	joined := new(atomic.Bool)
	source, err := factory(c.cfg, func() { joined.Store(true) })
	if err != nil {
		return err
	}
	c.source, c.joined = source, joined
	// A new member may own different partitions; lag is rebuilt from its polls.
	c.lagMu.Lock()
	c.lag = nil
	c.lagMu.Unlock()
	return nil
}

func newRecordSource(cfg KafkaConfig, onJoined func()) (RecordSource, error) {
	// Writes in a poll share a 60-second deadline. The final commit has its
	// own 30-second budget, leaving headroom for the rebalance.
	// Assignment callbacks also run for an empty assignment.
	client, err := kgo.NewClient(kgo.SeedBrokers(cfg.Brokers...), kgo.ClientID(cfg.ClientID), kgo.ConsumeTopics(cfg.Topic), kgo.ConsumerGroup(cfg.Group), kgo.DisableAutoCommit(), kgo.BlockRebalanceOnPoll(), kgo.ConsumeStartOffset(kgo.NewOffset().AtStart()), kgo.ConsumeResetOffset(consumeResetOffset(cfg.OffsetResetPolicy)), kgo.WithLogger(kgoWarnLogger{}), kgo.FetchMaxBytes(4*MaxRecordBytes), kgo.FetchMaxPartitionBytes(MaxRecordBytes+1024), kgo.MaxConcurrentFetches(1), kgo.BrokerMaxReadBytes(8*MaxRecordBytes), kgo.RebalanceTimeout(2*time.Minute),
		kgo.OnPartitionsAssigned(func(context.Context, *kgo.Client, map[string][]int32) { onJoined() }))
	if err != nil {
		return nil, err
	}
	return client, nil
}

func (c *Consumer) processOnce(ctx context.Context) error { return c.processWithin(ctx, ctx) }

// processWithin never commits past a failed record. On failure its source may
// have advanced its fetch cursor and must not be polled again. pollCtx bounds
// only the wait for a record; a fetched record is written and committed under
// ctx and the per-request timeouts, so the poll deadline never interrupts it.
// errRecoveryPoll is returned only when pollCtx ended with nothing fetched.
func (c *Consumer) processWithin(ctx, pollCtx context.Context) (err error) {
	limit := c.pollLimit
	if limit == 0 {
		limit = maxPollRecords
	}
	fetches := c.source.PollRecords(pollCtx, limit)
	c.notePoll()
	defer c.source.AllowRebalance()
	records := fetches.Records()
	c.noteHighWatermarks(fetches)
	if len(records) == 0 && ctx.Err() == nil && pollCtx.Err() != nil {
		if err := fetches.Err(); err == nil || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			return errRecoveryPoll
		}
	}
	if err := fetches.Err(); err != nil {
		return kafkaFailure(err)
	}
	if len(records) == 0 {
		// An idle consumer still reports its lag.
		if ctx.Err() == nil {
			c.reportLag(ctx)
		}
		return ctx.Err()
	}
	if len(records) > limit {
		return errors.New("observedcatalog: poll exceeded record bound")
	}
	batches, err := decodeConsumerBatches(c.cfg.Topic, records)
	if err != nil {
		return err
	}
	budget := c.workBudget
	if budget == 0 {
		budget = 2 * maxClickHouseRequestTimeout
	}
	start := time.Now()
	workDeadline := start.Add(budget)
	work, cancel := context.WithDeadline(ctx, workDeadline)
	defer func() {
		// A quorum write can run out of whole milliseconds before work expires.
		// A shorter per-table deadline does not constrain the poll size.
		var quorum insufficientQuorumBudget
		if ctx.Err() == nil && (work.Err() == context.DeadlineExceeded ||
			errors.As(err, &quorum) && quorum.deadline.Equal(workDeadline)) {
			c.pollLimit = max(1, len(records)/2)
		}
		cancel()
	}()
	for _, batch := range batches {
		// If an earlier commit consumed the remaining write budget, rejoin
		// at the committed prefix rather than holding up a rebalance.
		if err := work.Err(); err != nil {
			return transientFailure{err}
		}
		if err := c.sink.Insert(work, batch.rows); err != nil {
			if work.Err() == context.DeadlineExceeded && errors.Is(err, context.DeadlineExceeded) {
				return transientFailure{err}
			}
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := c.commitBatch(ctx, batch); err != nil {
			return err
		}
	}
	// Grow only when a full poll finished with headroom for more work.
	if len(records) == limit && time.Since(start) < budget/2 {
		c.pollLimit = min(limit+1, maxPollRecords)
	}
	c.reportLag(ctx)
	return nil
}

type consumerBatch struct {
	rows           Batch
	bytes          int
	offsets        map[int32]kgo.EpochOffset
	counts         map[int32]uint64
	partitionBytes map[int32]uint64
	stamps         map[int32]time.Time
}

// noteHighWatermarks records each healthy partition's high watermark from a
// poll. It only observes the fetches.
func (c *Consumer) noteHighWatermarks(fetches kgo.Fetches) {
	if !c.lagReporting {
		return
	}
	c.lagMu.Lock()
	defer c.lagMu.Unlock()
	fetches.EachPartition(func(p kgo.FetchTopicPartition) {
		if p.Err != nil || p.HighWatermark < 0 {
			return
		}
		state := c.lagState(p.Partition)
		state.highWatermark, state.hasHighWater = p.HighWatermark, true
	})
}

// noteCommit records a confirmed commit: the next offset of the partition, the
// timestamp of the last record it covers, and the committed record count and
// payload byte total for mean record-size estimation.
func (c *Consumer) noteCommit(partition int32, next int64, last time.Time, records, bytes uint64) {
	if !c.lagReporting {
		return
	}
	c.lagMu.Lock()
	defer c.lagMu.Unlock()
	state := c.lagState(partition)
	state.committed, state.committedAt, state.hasCommit = next, last, true
	state.committedRecords += records
	state.committedBytes += bytes
}

// notePoll records that a poll returned, with or without records.
func (c *Consumer) notePoll() {
	if !c.lagReporting {
		return
	}
	c.lagMu.Lock()
	defer c.lagMu.Unlock()
	c.lastPoll = c.lagNow()
}

func (c *Consumer) lagNow() time.Time {
	if c.lagClock != nil {
		return c.lagClock()
	}
	return time.Now()
}

// lagState requires lagMu.
func (c *Consumer) lagState(partition int32) *partitionLag {
	if c.lag == nil {
		c.lag = make(map[int32]*partitionLag)
	}
	state := c.lag[partition]
	if state == nil {
		state = new(partitionLag)
		c.lag[partition] = state
	}
	return state
}

// lagSummary covers the partitions with both a high watermark and a confirmed
// commit. A partition's lag is its high watermark minus the next committed
// offset; its age is the time since the last committed record's timestamp,
// and zero when the partition is caught up or the record has no timestamp.
// It requires lagMu.
func (c *Consumer) lagSummary(now time.Time) (partitions int, maxRecords int64, maxSeconds float64, maxBytesEst float64) {
	for _, state := range c.lag {
		if !state.hasCommit || !state.hasHighWater {
			continue
		}
		partitions++
		records := max(0, state.highWatermark-state.committed)
		maxRecords = max(maxRecords, records)
		if records > 0 && !state.committedAt.IsZero() {
			maxSeconds = max(maxSeconds, now.Sub(state.committedAt).Seconds())
		}
		if records > 0 && state.committedRecords > 0 {
			meanBytes := float64(state.committedBytes) / float64(state.committedRecords)
			maxBytesEst = max(maxBytesEst, float64(records)*meanBytes)
		}
	}
	return partitions, maxRecords, maxSeconds, maxBytesEst
}

// reportLag emits one lag line, at most once per lagInterval across the poll
// loop and the lag ticker. It only reports and never affects commits or the
// outcome of a poll.
func (c *Consumer) reportLag(ctx context.Context) {
	if !c.lagReporting {
		return
	}
	c.lagMu.Lock()
	defer c.lagMu.Unlock()
	now := c.lagNow()
	if !c.lastLagLine.IsZero() && now.Sub(c.lastLagLine) < c.lagInterval {
		return
	}
	c.lastLagLine = now
	partitions, maxRecords, maxSeconds, maxBytesEst := c.lagSummary(now)
	retention := c.cfg.Retention.Seconds()
	ratio := 0.0
	if retention > 0 {
		ratio = maxSeconds / retention
	}
	retentionBytes := c.cfg.RetentionBytes
	bytesRatio := 0.0
	if retentionBytes > 0 {
		bytesRatio = maxBytesEst / float64(retentionBytes)
	}
	sincePoll := 0.0
	if !c.lastPoll.IsZero() {
		sincePoll = max(0, now.Sub(c.lastPoll).Seconds())
	}
	slog.LogAttrs(ctx, slog.LevelInfo, "observed catalog consumer lag",
		slog.String("topic", c.cfg.Topic), slog.Int("partitions", partitions),
		slog.Int64("max_lag_records", maxRecords), slog.Float64("max_lag_seconds", maxSeconds),
		slog.Float64("retention_seconds", retention), slog.Float64("lag_retention_ratio", ratio),
		slog.Float64("max_lag_bytes_est", maxBytesEst),
		slog.Int64("retention_bytes", retentionBytes), slog.Float64("lag_retention_bytes_ratio", bytesRatio),
		slog.Float64("seconds_since_last_poll", sincePoll))
}

// startLagTicker reports lag from the last computed state while a poll blocks
// on an idle topic. The returned stop function ends the ticker and waits for
// it; the ticker also ends with ctx. It never polls or commits.
func (c *Consumer) startLagTicker(ctx context.Context) (stop func()) {
	if !c.lagReporting {
		return func() {}
	}
	ctx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	// A consumer that never completes its first poll still shows a growing
	// time since the last poll.
	c.lagMu.Lock()
	if c.lastPoll.IsZero() {
		c.lastPoll = c.lagNow()
	}
	c.lagMu.Unlock()
	// Ticking at half the interval keeps lines within 1.5 intervals of each
	// other when a poll-driven line lands between ticks.
	period := c.lagInterval / 2
	if period <= 0 {
		period = defaultLagInterval / 2
	}
	go func() {
		defer close(done)
		ticker := time.NewTicker(period)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				c.reportLag(ctx)
			}
		}
	}()
	return func() {
		cancel()
		<-done
	}
}

// Validate the whole poll before any write. Keep records intact and in fetch
// order; summing canonical envelope sizes conservatively bounds the combined
// rows, even when Kafka delivers compressed records in a single fetch.
func decodeConsumerBatches(topic string, records []*kgo.Record) ([]consumerBatch, error) {
	var batches []consumerBatch
	var batch *consumerBatch
	for _, record := range records {
		if record == nil || record.Topic != topic || record.Offset < 0 || record.Partition < 0 {
			return nil, errors.New("observedcatalog: invalid Kafka coordinates")
		}
		rows, err := Decode(record.Value)
		if err != nil {
			return nil, fmt.Errorf("observedcatalog: poison record partition=%d offset=%d: %w", record.Partition, record.Offset, err)
		}
		if batch == nil || batch.bytes+len(record.Value) > MaxRecordBytes ||
			len(batch.rows.Keys)+len(batch.rows.Values)+len(rows.Keys)+len(rows.Values) > MaxRecordRows {
			batches = append(batches, consumerBatch{
				rows:           rows,
				offsets:        make(map[int32]kgo.EpochOffset),
				counts:         make(map[int32]uint64),
				partitionBytes: make(map[int32]uint64),
				stamps:         make(map[int32]time.Time),
			})
			batch = &batches[len(batches)-1]
		} else {
			batch.rows.Keys = append(batch.rows.Keys, rows.Keys...)
			batch.rows.Values = append(batch.rows.Values, rows.Values...)
		}
		batch.bytes += len(record.Value)
		batch.counts[record.Partition]++
		batch.partitionBytes[record.Partition] += uint64(len(record.Value))
		if next := record.Offset + 1; next > batch.offsets[record.Partition].Offset {
			batch.offsets[record.Partition] = kgo.EpochOffset{Epoch: record.LeaderEpoch, Offset: next}
			batch.stamps[record.Partition] = record.Timestamp
		}
	}
	return batches, nil
}

var errUnconfirmedPartition = transientFailure{errors.New("observedcatalog: partition commit not confirmed")}

func (c *Consumer) commitBatch(ctx context.Context, batch consumerBatch) error {
	commit, stop := context.WithTimeout(ctx, c.cfg.Timeout)
	defer stop()
	offsets := map[string]map[int32]kgo.EpochOffset{c.cfg.Topic: batch.offsets}
	var response *kmsg.OffsetCommitResponse
	var failure error
	c.source.CommitOffsetsSync(commit, offsets, func(_ *kgo.Client, _ *kmsg.OffsetCommitRequest, resp *kmsg.OffsetCommitResponse, err error) {
		response, failure = resp, err
	})
	if failure != nil {
		return kafkaFailure(failure)
	}

	// Only a unique success for a requested partition confirms its records.
	results := make(map[int32]error, len(batch.offsets))
	if response != nil {
		for _, topic := range response.Topics {
			if topic.Topic != c.cfg.Topic {
				continue
			}
			for _, p := range topic.Partitions {
				if _, duplicate := results[p.Partition]; duplicate {
					results[p.Partition] = errUnconfirmedPartition
				} else {
					results[p.Partition] = kerr.ErrorForCode(p.ErrorCode)
				}
			}
		}
	}
	for partition, offset := range batch.offsets {
		err, ok := results[partition]
		if !ok {
			err = errUnconfirmedPartition
		}
		if err != nil {
			// A terminal error takes precedence over a retryable partition.
			var transient transientFailure
			if failure == nil || errors.As(failure, &transient) {
				failure = kafkaFailure(err)
			}
			continue
		}
		if c.committedOffsets == nil {
			c.committedOffsets = make(map[int32]int64)
		}
		c.committedOffsets[partition] = offset.Offset
		c.noteCommit(
			partition,
			offset.Offset,
			batch.stamps[partition],
			batch.counts[partition],
			batch.partitionBytes[partition],
		)
		c.processedRecords += batch.counts[partition]
	}
	if failure != nil {
		return failure
	}
	c.committedBatches++
	if c.committedBatches%consumerProgressInterval == 0 {
		offsets := make([]slog.Attr, 0, len(c.committedOffsets))
		for partition, offset := range c.committedOffsets {
			offsets = append(offsets, slog.Int64(strconv.FormatInt(int64(partition), 10), offset))
		}
		slog.LogAttrs(ctx, slog.LevelInfo, "observed catalog consumer progress",
			slog.Uint64("records", c.processedRecords), slog.Uint64("batches", c.committedBatches),
			slog.GroupAttrs("committed_offsets", offsets...))
		c.committedOffsets = nil
	}
	return nil
}

// Dependency failures and exhausted poll work budgets can recover on rejoin.
// Decode, configuration, authorization and offset-reset errors remain terminal.
type transientFailure struct{ error }

func (e transientFailure) Unwrap() error { return e.error }

func kafkaFailure(err error) error {
	var network net.Error
	if kerr.IsRetriable(err) || errors.As(err, &network) || errors.Is(err, io.EOF) ||
		errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, kerr.IllegalGeneration) ||
		errors.Is(err, kerr.UnknownMemberID) || errors.Is(err, kerr.RebalanceInProgress) {
		return transientFailure{err}
	}
	return err
}

func (c *Consumer) Run(ctx context.Context) error {
	defer c.startLagTicker(ctx)()
	ceiling := c.retryCeiling
	if ceiling <= 0 {
		ceiling = defaultRetryCeiling
	}
	var since time.Time
	delay := time.Second
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		// While recovering, the retry window also bounds the wait for the
		// replacement member to rejoin and fetch.
		pollCtx, stopPoll := ctx, context.CancelFunc(func() {})
		if !since.IsZero() {
			pollCtx, stopPoll = context.WithDeadline(ctx, since.Add(ceiling))
		}
		before := c.processedRecords
		err := c.processWithin(ctx, pollCtx)
		stopPoll()
		// A confirmed prefix is progress even if a later batch needs replay.
		if err == nil || c.processedRecords != before {
			since = time.Time{}
			delay = time.Second
		}
		if err == nil {
			continue
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if errors.Is(err, errRecoveryPoll) {
			// An assigned member with nothing to redeliver has recovered and
			// is idle. Without an assignment the group never accepted it.
			if c.joined != nil && c.joined.Load() {
				since = time.Time{}
				delay = time.Second
				continue
			}
			return fmt.Errorf("observedcatalog: retry window expired: %w", err)
		}
		var transient transientFailure
		if !errors.As(err, &transient) {
			return err
		}
		if since.IsZero() {
			since = time.Now()
		}
		// Release group ownership before backing off. A new client starts at
		// the group's committed offset, including after an ambiguous commit.
		c.Close()
		c.source = nil
		wait := delay/2 + time.Duration(rand.Int64N(int64(delay/2)))
		if time.Since(since)+wait >= ceiling {
			return fmt.Errorf("observedcatalog: retry window expired: %w", err)
		}
		slog.Warn("observed consumer will rejoin after dependency failure", "delay", wait)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
		delay = min(2*delay, time.Minute)
		if err := c.openSource(); err != nil {
			return err
		}
	}
}
func (c *Consumer) Close() {
	if c != nil && c.source != nil {
		c.source.CloseAllowingRebalance()
	}
}

func consumeResetOffset(policy string) kgo.Offset {
	switch strings.ToLower(strings.TrimSpace(policy)) {
	case OffsetResetLatest:
		return kgo.NewOffset().AtEnd()
	case OffsetResetNone:
		return kgo.NoResetOffset()
	default:
		return kgo.NewOffset().AtStart()
	}
}

type kgoWarnLogger struct{}

func (kgoWarnLogger) Level() kgo.LogLevel {
	return kgo.LogLevelWarn
}

func (kgoWarnLogger) Log(level kgo.LogLevel, msg string, keyvals ...any) {
	switch level {
	case kgo.LogLevelError:
		slog.Default().Error("observedcatalog kafka: "+msg, keyvals...)
	case kgo.LogLevelWarn:
		slog.Default().Warn("observedcatalog kafka: "+msg, keyvals...)
	}
}
