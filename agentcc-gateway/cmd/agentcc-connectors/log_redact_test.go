package main

import (
	"bytes"
	"context"
	"encoding/json"
	"log"
	"log/slog"
	"strings"
	"testing"
)

// run installs its own JSON handler on the stderr it is given, and logs an
// operator's flag text as it is. A credential URL pasted into the command line
// as a positional argument therefore reaches the log stream as written. The
// synthetic secrets below sit on provider.invalid.
//
// An --addr written as a URL also reaches the log, but net.Listen rewrites it
// in its error ("lookup tcp///host...: unknown port"), dropping the "://" a URL
// redactor looks for, so that path is not a case here.

type connectorsLogForm struct {
	name   string
	url    string
	secret string
}

func connectorsLogForms() []connectorsLogForm {
	return []connectorsLogForm{
		{"key query", "https://provider.invalid/v1/models?alt=sse&key=SYNTHCNKEY001", "SYNTHCNKEY001"},
		{"sig query", "https://provider.invalid/container/blob?sv=2024-01-01&sig=SYNTHCNSIG002", "SYNTHCNSIG002"},
		{"api_key query", "https://provider.invalid/v1/chat?api_key=SYNTHCNAPIKEY003", "SYNTHCNAPIKEY003"},
		{"access_token query", "https://provider.invalid/v1/models?access_token=SYNTHCNACCESS004", "SYNTHCNACCESS004"},
		{"user and password", "https://svc:SYNTHCNPASS005@provider.invalid/v1/chat", "SYNTHCNPASS005"},
		{"user only token", "https://SYNTHCNTOKEN006@provider.invalid/v1/chat", "SYNTHCNTOKEN006"},
		{"bad escape query", "https://provider.invalid/v1/chat?token=SYNTHCNBADESC007&x=%zz", "SYNTHCNBADESC007"},
	}
}

// runCapturingLog runs the binary's run with args and returns what its logger
// wrote, restoring the slog default and the log package run replaced.
func runCapturingLog(t *testing.T, args []string, wantCode int) []byte {
	t.Helper()
	prevDefault := slog.Default()
	prevLogWriter, prevLogFlags, prevLogPrefix := log.Writer(), log.Flags(), log.Prefix()
	t.Cleanup(func() {
		slog.SetDefault(prevDefault)
		log.SetOutput(prevLogWriter)
		log.SetFlags(prevLogFlags)
		log.SetPrefix(prevLogPrefix)
	})
	var stderr syncBuffer
	if code := run(context.Background(), args, &stderr); code != wantCode {
		t.Fatalf("run(%q) = %d, want %d:\n%s", args, code, wantCode, stderr.String())
	}
	return []byte(stderr.String())
}

// assertConnectorsLogClean is the RED assertion: run logged a JSON record
// whose msg starts with marker, every line is one JSON object, and no
// synthetic credential is anywhere in the bytes.
func assertConnectorsLogClean(t *testing.T, out []byte, marker, secret string) {
	t.Helper()
	found := false
	for _, line := range bytes.Split(bytes.TrimRight(out, "\n"), []byte("\n")) {
		var rec map[string]any
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatalf("a log line is not one JSON object (%v):\n%s", err, line)
		}
		if msg, _ := rec["msg"].(string); strings.HasPrefix(msg, marker) {
			found = true
			if !bytes.Contains(line, []byte("provider.invalid")) {
				t.Errorf("the record lost the host, which is diagnostic, not secret:\n%s", line)
			}
		}
	}
	if !found {
		t.Fatalf("no record whose msg starts with %q:\n%s", marker, out)
	}
	if bytes.Contains(out, []byte(secret)) || bytes.Contains(out, []byte("SYNTH")) {
		t.Errorf("credential %s reached the log:\n%s", secret, out)
	}
}

func TestConnectorsRunLogRedactsCredentialURLs(t *testing.T) {
	for _, form := range connectorsLogForms() {
		t.Run("positional argument/"+form.name, func(t *testing.T) {
			out := runCapturingLog(t, []string{form.url}, exitUsage)
			assertConnectorsLogClean(t, out, "agentcc-connectors: bad flags", form.secret)
		})
	}
}

// Control: a run that logs nothing secret keeps its records as they were.
func TestConnectorsRunLogPlainValuesUnchanged(t *testing.T) {
	out := runCapturingLog(t, []string{"--addr", "https://provider.invalid/v1", "--catalog-dir", cn4Catalog}, exitFail)
	lines := bytes.Split(bytes.TrimRight(out, "\n"), []byte("\n"))
	var rec map[string]any
	if err := json.Unmarshal(lines[len(lines)-1], &rec); err != nil {
		t.Fatalf("%v:\n%s", err, out)
	}
	if rec["level"] != "ERROR" || rec["msg"] != "agentcc-connectors: cannot listen" || rec["addr"] != "https://provider.invalid/v1" {
		t.Errorf("the record changed:\n%s", out)
	}
	if e, _ := rec["error"].(string); !strings.Contains(e, "provider.invalid/v1") {
		t.Errorf("the listener error lost the address:\n%s", out)
	}

	out = runCapturingLog(t, []string{"plain-argument"}, exitUsage)
	if !bytes.Contains(out, []byte(`"msg":"agentcc-connectors: bad flags","error":"unexpected argument \"plain-argument\""}`)) {
		t.Errorf("the bad-flags record changed:\n%s", out)
	}
}
