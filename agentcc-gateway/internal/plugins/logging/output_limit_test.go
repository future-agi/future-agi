package logging

import (
	"bytes"
	"log/slog"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The request's log line names the output limit the gateway sent.
func TestRequestLogNamesTheGatewaysOutputLimit(t *testing.T) {
	for limit, want := range map[int]bool{65_536: true, 0: false} {
		var logs bytes.Buffer
		previous := slog.Default()
		slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
		rc := models.AcquireRequestContext()
		rc.Billing.OutputLimit = limit
		emitToLog(buildRecord(rc, config.RequestLoggingConfig{}))
		rc.Release()
		slog.SetDefault(previous)
		if got := strings.Contains(logs.String(), `"output_limit":65536`); got != want {
			t.Errorf("limit %d: named = %v, want %v: %s", limit, got, want, &logs)
		}
	}
}
