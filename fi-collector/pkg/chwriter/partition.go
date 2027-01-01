package chwriter

import (
	"errors"
	"net/http"
	"strings"
)

// maxPartitionsPerInsert is the most partitions one insert may touch:
// ClickHouse refuses a block that spans more than
// max_partitions_per_insert_block of them, 100 by default.
const maxPartitionsPerInsert = 100

// timePartition says how a table's partition is read off a row: the first
// width bytes of the DateTime64 text ("YYYY-MM-DD hh:mm:ss.ffffff", UTC) in
// column.
type timePartition struct {
	column string
	width  int
}

// spanPartition is PARTITION BY toDate(start_time), the span table's.
var spanPartition = timePartition{"start_time", len("2006-01-02")}

// timePartitions holds the tables partitioned by a time the client chose, so
// that one batch may touch any number of partitions.
var timePartitions = map[string]timePartition{
	"spans":  spanPartition,
	"traces": {"created_at", len("2006-01")}, // PARTITION BY toYYYYMM(created_at)
}

// of returns the partition key of row. Rows without a readable time share
// one key: ClickHouse gives them the column's default, or refuses them.
func (p timePartition) of(row map[string]any) string {
	at, _ := row[p.column].(string)
	return at[:min(len(at), p.width)]
}

// blocks groups the positions of rows into blocks that each touch at most
// maxPartitionsPerInsert partitions. Partitions go to blocks in the order
// they first appear, so every row of a partition is in the same block, and
// positions stay ascending within a block. It returns nil when one block can
// hold all rows, the usual case.
func (p timePartition) blocks(rows []map[string]any) [][]int {
	if len(rows) <= maxPartitionsPerInsert {
		return nil
	}
	blockOf := map[string]int{}
	last := p.of(rows[0])
	blockOf[last] = 0
	for _, row := range rows[1:] {
		key := p.of(row)
		if key == last {
			continue
		}
		last = key
		if _, ok := blockOf[key]; !ok {
			blockOf[key] = len(blockOf) / maxPartitionsPerInsert
		}
	}
	if len(blockOf) <= maxPartitionsPerInsert {
		return nil
	}
	out := make([][]int, (len(blockOf)-1)/maxPartitionsPerInsert+1)
	for i, row := range rows {
		b := blockOf[p.of(row)]
		out[b] = append(out[b], i)
	}
	return out
}

// InsertBlocks groups the positions of rows, bound for table, into the
// inserts to send them in, so that none touches more partitions than
// ClickHouse accepts in one insert. It returns nil when one insert can hold
// all rows. Insert and InsertBestEffort split their rows themselves; it is
// for callers of InsertTable and InsertTableWith.
func InsertBlocks(table string, rows []map[string]any) [][]int {
	p, ok := timePartitions[table]
	if !ok {
		return nil
	}
	return p.blocks(rows)
}

// pick returns the rows at positions.
func pick(rows []map[string]any, positions []int) []map[string]any {
	out := make([]map[string]any, len(positions))
	for i, at := range positions {
		out[i] = rows[at]
	}
	return out
}

// batchOrder is the order a span batch is sent in when it is grouped into
// partition blocks. The zero value is the caller's own order, in one block.
type batchOrder struct {
	at   []int  // at[i] is the caller's position of the i-th row sent
	ends []bool // ends[i] marks the i-th row sent as the last of its block
}

// newBatchOrder is the order that sends n rows block after block.
func newBatchOrder(blocks [][]int, n int) batchOrder {
	o := batchOrder{at: make([]int, 0, n), ends: make([]bool, n)}
	for _, block := range blocks {
		o.at = append(o.at, block...)
		o.ends[len(o.at)-1] = true
	}
	return o
}

// position is the caller's position of the i-th row sent.
func (o batchOrder) position(i int) int {
	if o.at == nil {
		return i
	}
	return o.at[i]
}

// endsBlock reports whether an insert must end with the i-th row sent.
func (o batchOrder) endsBlock(i int) bool {
	return i < len(o.ends) && o.ends[i]
}

// restore copies marks, set by position in the order sent, to the caller's
// positions in out; a nil out (marks not wanted) copies nothing.
func (o batchOrder) restore(out, marks []bool) {
	if out == nil {
		return
	}
	for i, at := range o.at {
		out[at] = marks[i]
	}
}

// codeTooManyParts is ClickHouse's TOO_MANY_PARTS. It is raised both for one
// insert block that touches too many partitions and for a table that has too
// many parts waiting to be merged.
const codeTooManyParts = 252

// isPartitionLimit reports whether err carries a ClickHouse response that
// refused an insert because one block of it touches too many partitions. It
// is false for a table with too many parts: that passes once they are merged.
func isPartitionLimit(err error) bool {
	var se *StatusError
	return errors.As(err, &se) && se.Code == codeTooManyParts &&
		strings.Contains(se.Message, "Too many partitions for single INSERT block")
}

// bodyRefused reports whether a failed insert would fail again with the same
// body: a 4xx other than 429 (a schema or data fault), or a block that
// touches too many partitions, which ClickHouse answers with a 500. Any other
// failure is worth a retry.
func bodyRefused(status int, err error) bool {
	if status >= 400 && status < 500 {
		return status != http.StatusTooManyRequests
	}
	return isPartitionLimit(err)
}
