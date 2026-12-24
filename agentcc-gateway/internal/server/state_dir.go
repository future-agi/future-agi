package server

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// The share of the state folder that each kind of state may take, in percent:
// one kind that is full never leaves another without room.
const (
	filesStatePercent     = 50
	responsesStatePercent = 20
	batchesStatePercent   = 10
)

// The folders in the state folder.
const (
	filesStateDir     = "files"
	responsesStateDir = "responses"
	batchesStateDir   = "batches"
)

// cleanResponsesEvery is how often expired responses are removed. Tests
// shorten it.
var cleanResponsesEvery = time.Minute

// UseStateDir keeps uploaded files, stored responses and batches in root, so
// that they survive a restart. Call it after New and before Start, on a gateway without
// Redis. From here on the server owns root, also when this returns an error:
// Shutdown closes it.
func (s *Server) UseStateDir(root *statedir.Root) error {
	s.stateRoot = root
	filesDir, err := root.Dir(filesStateDir, filesStatePercent)
	if err != nil {
		return err
	}
	responsesDir, err := root.Dir(responsesStateDir, responsesStatePercent)
	if err != nil {
		return err
	}
	s.handlers.fileStore = files.NewDirStore(filesDir)
	s.handlers.responsesStore = responses.NewDirStore(responsesDir, responses.DefaultResponseTTL)
	s.stateDirUsed = true

	retention := s.cfg.Batches.Retention(true)
	batches, err := batch.OpenDiskStore(root.Share(batchesStateDir, batchesStatePercent), retention)
	if err != nil {
		slog.Error("batches are kept in memory only: their part of the state folder cannot be used", "error", err)
		return nil
	}
	s.batchProcessor.Stop()
	s.batchProcessor = s.newBatchProcessor(nil, batch.WithDiskStore(batches), batch.WithRetention(retention))
	return nil
}

// damagedAPIError is the answer for a file or a response whose record on the
// disk is damaged. It is not a 503: to try again never helps.
func damagedAPIError(code, message string, err error) *models.APIError {
	slog.Error("a record of the state folder is damaged", "code", code, "error", err)
	return &models.APIError{Status: http.StatusGone, Type: models.ErrTypeNotFound, Code: code, Message: message}
}

// closeStateDir lets another gateway use the state folder. It is the last step
// of a shutdown in which every request ended: one that is still running can
// write to the folder, which then stays locked until the process ends.
func (s *Server) closeStateDir() {
	if s.stateRoot == nil {
		return
	}
	if err := s.stateRoot.Close(); err != nil {
		slog.Warn("the state folder was not released", "error", err)
	}
}

// startCleaningResponses removes expired responses in the background until
// stopCleaningResponses.
func (s *Server) startCleaningResponses() {
	store := s.handlers.responsesStore
	if store == nil || store.Shared() {
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	s.stopCleaning, s.cleaningDone = cancel, make(chan struct{})
	every := s.cleanEvery
	go func() {
		defer close(s.cleaningDone)
		store.KeepClean(ctx, every)
	}()
}

// stopCleaningResponses waits for the removal that is under way, at most until
// ctx ends. Call it once the listeners have stopped.
func (s *Server) stopCleaningResponses(ctx context.Context) error {
	if s.stopCleaning == nil {
		return nil
	}
	s.stopCleaning()
	select {
	case <-s.cleaningDone:
		return nil
	case <-ctx.Done():
		return fmt.Errorf("the removal of expired responses did not stop: %w", ctx.Err())
	}
}
