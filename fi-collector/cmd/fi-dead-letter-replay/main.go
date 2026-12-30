// Command fi-dead-letter-replay inserts the rows of a dead-letter snapshot
// that TrajectDB does not have yet. It reads only a rotated snapshot, never
// the collector's live file; it skips spans TrajectDB already has, because the
// last row to arrive wins there and an old one would replace a newer; it holds
// rows of traces the user deleted; it refuses rows older than --max-age unless
// told otherwise; and it never reports usage (rows were billed when the
// collector drained them). The default is a read-only preview.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"runtime/debug"
	"syscall"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

const usage = `Replay a collector dead-letter snapshot into TrajectDB.

  fi-dead-letter-replay --file /var/lib/fi-collector/dead_letter.jsonl --rotate
  fi-dead-letter-replay --file /var/lib/fi-collector/dead_letter.jsonl.replay-20261215T101500Z [--apply]

--rotate renames the live file to FILE.replay-<UTC time> (the collector starts
a new file on its next dead-letter write), waits --settle, then reads the
snapshot. Without --rotate, --file must already be such a snapshot.

Without --apply nothing is written: the run counts the rows it would insert.
With --apply, rows that are not inserted (older than --max-age, malformed,
refused by TrajectDB) go to SNAPSHOT.remainder, progress is kept in
SNAPSHOT.replayed so a rerun resumes, and a fully read snapshot is renamed
SNAPSHOT.done.

--max-age (default 2880h, 120 days) refuses older rows: retention may have
deleted them on purpose. Retention is set per organization (14 days and up),
so pass a lower --max-age when the rows' organizations keep spans for less.
Pass --include-older-than-retention only once that is ruled out.

Spans, curated_traces and simulation_recording_provenance rows of a trace a user
deleted (a row in deleted_traces) are kept in the remainder, never inserted. A
run stops when that cannot be checked.

Snapshots from before the move to TrajectDB can be replayed too: their rows are
rewritten first. Spans whose payload was in trajectory_items stay in the
remainder.

TrajectDB: FI_TRAJECTDB_URL, FI_TRAJECTDB_API_KEY or FI_TRAJECTDB_API_KEY_FILE,
FI_TRAJECTDB_DATABASE, FI_TRAJECTDB_CA_CERT_FILE, as for the collector. The tool
sets GOMEMLIMIT=64MiB unless GOMEMLIMIT is set.
`

type options struct {
	path          string
	rotate, apply bool
	settle        time.Duration
	batchRows     int
	batchBytes    int
	maxLineBytes  int
	rate          int
	maxAge        time.Duration
	includeOld    bool
	db            tdbwriter.Config
}

func parseOptions(args []string, getenv func(string) string) (options, error) {
	var o options
	fs := flag.NewFlagSet("fi-dead-letter-replay", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.StringVar(&o.path, "file", "", "dead-letter snapshot (or, with --rotate, the live dead-letter file)")
	fs.BoolVar(&o.rotate, "rotate", false, "rename the live file to a snapshot first, then read the snapshot")
	fs.DurationVar(&o.settle, "settle", 10*time.Second, "wait after --rotate for an in-flight dead-letter write")
	fs.BoolVar(&o.apply, "apply", false, "insert rows and keep progress (default: read-only preview)")
	fs.IntVar(&o.batchRows, "batch-rows", 1000, "rows per batch, 1..10000")
	fs.IntVar(&o.batchBytes, "batch-bytes", 4<<20, "bytes per batch, 1KiB..64MiB")
	fs.IntVar(&o.maxLineBytes, "max-line-bytes", 32<<20, "longest line read; a longer one stops the run")
	fs.IntVar(&o.rate, "rate", 1000, "rows per second at most (0: no limit)")
	fs.DurationVar(&o.maxAge, "max-age", 120*24*time.Hour, "refuse rows older than this (set it to the shortest retention window concerned)")
	fs.BoolVar(&o.includeOld, "include-older-than-retention", false, "also replay rows older than --max-age")
	if err := fs.Parse(args); err != nil {
		return o, err
	}
	if fs.NArg() != 0 {
		return o, errors.New("unexpected positional arguments")
	}
	if o.path == "" {
		return o, errors.New("--file is required")
	}
	if o.batchRows < 1 || o.batchRows > 10000 || o.batchBytes < 1<<10 || o.batchBytes > 64<<20 ||
		o.maxLineBytes < 1<<10 || o.rate < 0 || o.maxAge <= 0 || o.settle < 0 || o.settle > 5*time.Minute {
		return o, errors.New("invalid batch, line, rate, age or settle bounds")
	}
	var err error
	if o.db, err = o.db.WithEnv(getenv); err != nil {
		return o, err
	}
	if o.db.URL == "" {
		return o, errors.New("FI_TRAJECTDB_URL is required")
	}
	return o, nil
}

func run(ctx context.Context, args []string, getenv func(string) string, out io.Writer, log *slog.Logger) error {
	o, err := parseOptions(args, getenv)
	if err != nil {
		return err
	}
	// Before the rotation, so a bad setting does not leave a rotated file.
	o.db.Logger = log
	client, err := tdbwriter.NewClient(o.db)
	if err != nil {
		return err
	}
	path, err := snapshotPath(o.path, o.rotate, time.Now())
	if err != nil {
		return err
	}
	if o.rotate {
		fmt.Fprintf(out, "rotated to %s; waiting %s\n", path, o.settle)
		select {
		case <-time.After(o.settle):
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	r := &replayer{opts: o, path: path, db: &trajectDB{client: client}, now: time.Now, out: out}
	return r.run(ctx)
}

func main() {
	if os.Getenv("GOMEMLIMIT") == "" {
		// It may share a collector pod's memory: stay small.
		debug.SetMemoryLimit(64 << 20)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	err := run(ctx, os.Args[1:], os.Getenv, os.Stdout, log)
	if errors.Is(err, flag.ErrHelp) {
		fmt.Fprint(os.Stdout, usage)
		return
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "dead-letter replay:", err)
		os.Exit(1)
	}
}
