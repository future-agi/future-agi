package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/files"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// The Files API is served from the gateway's own file store; no provider is
// called. Each request runs the pipeline as a request to a model endpoint
// does (runPassedThrough): key authentication, rate limits and the request
// log apply, and a refused upload is never read.

// errFilesNotConfigured answers the Files API on a gateway with no file store.
func errFilesNotConfigured() *models.APIError {
	return &models.APIError{
		Status:  http.StatusNotImplemented,
		Type:    models.ErrTypeServer,
		Code:    "not_configured",
		Message: "File storage is not configured",
	}
}

// serveFiles runs a Files API request (operation) through the pipeline and,
// once call has served it, writes the JSON answer it returned with 200, or
// the error it was refused with. call gets the org of the key KeyAuth
// authenticated (callerOrgID's rule).
func (h *Handlers) serveFiles(w http.ResponseWriter, r *http.Request, operation string, call func(orgID string) (any, error)) {
	if h.fileStore == nil {
		models.WriteError(w, errFilesNotConfigured())
		return
	}
	if h.asyncKeyRequired && h.keyStore == nil {
		models.WriteError(w, models.ErrUnauthorized("Invalid or missing API key"))
		return
	}
	rc := h.setupPassedThroughRC(r, "files", operation)
	// A delete runs the pipeline, but no budget or credit limit refuses it:
	// a key out of budget can still clean up its files.
	rc.Flags.NoSpend = r.Method == http.MethodDelete
	defer rc.Release()

	var answer any
	defer func() {
		if file, ok := answer.(*files.OpenFile); ok {
			file.Content.Close()
		}
	}()
	err := h.runPassedThrough(r.Context(), r, rc, nil, nil, func(context.Context, []byte) (int, error) {
		id, ok := h.callerIdentity(r)
		if !ok {
			return 0, middleware.ErrUnauthorizedKey(middleware.RequestAPIKey(r))
		}
		out, callErr := call(id.OrgID)
		if callErr != nil {
			return 0, callErr
		}
		answer = out
		return http.StatusOK, nil
	})
	if err != nil {
		models.WriteErrorFromError(w, err)
		return
	}
	if answer == nil {
		models.WriteError(w, errNoPassedThroughAnswer())
		return
	}
	if file, ok := answer.(*files.OpenFile); ok {
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("Content-Disposition", "attachment; filename=\""+file.Meta.Filename+"\"")
		w.Header().Set("Content-Length", strconv.FormatInt(file.Size, 10))
		w.WriteHeader(http.StatusOK)
		if _, err := io.Copy(w, file.Content); err != nil {
			// The length above tells the client that the file is not whole.
			slog.Warn("a file download ended early", "request_id", models.GetRequestID(r.Context()), "error", err)
		}
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(answer)
}

// errFileNotFound answers a file that is missing or another org's: the
// same 404 for both.
func errFileNotFound() *models.APIError {
	return models.ErrNotFound("file_not_found", "File not found")
}

// errFileTooLarge answers a file over limit bytes.
func errFileTooLarge(limit int64) *models.APIError {
	return &models.APIError{
		Status:  http.StatusRequestEntityTooLarge,
		Type:    models.ErrTypeInvalidRequest,
		Code:    "file_too_large",
		Message: "File exceeds maximum size of " + readableSize(limit),
	}
}

// readableSize formats n bytes as whole megabytes ("512MB"), or as kilobytes
// below one megabyte.
func readableSize(n int64) string {
	if n < 1<<20 {
		return strconv.FormatInt(n>>10, 10) + "KB"
	}
	return strconv.FormatInt(n>>20, 10) + "MB"
}

// orWaitForExpiry ends the advice on full file storage. Only files in a shared
// store expire; the others stay until they are deleted.
func orWaitForExpiry(store *files.Store) string {
	if store.Shared() {
		return " or wait for them to expire"
	}
	return ""
}

// Upload form bounds: the form around the file (its other fields and part
// headers) may add at most uploadFormOverhead bytes to the body, and the
// purpose and filename kept with the file are at most maxUploadPurposeBytes
// and maxUploadFilenameBytes long.
const (
	uploadFormOverhead     = 1 << 20
	maxUploadPurposeBytes  = 64
	maxUploadFilenameBytes = 1024
)

// UploadFile handles POST /v1/files.
func (h *Handlers) UploadFile(w http.ResponseWriter, r *http.Request) {
	h.serveFiles(w, r, "files.upload", func(orgID string) (any, error) {
		// Parse multipart form (max 512MB, or the shared store's lower per-file limit).
		maxFileSize := int64(512 << 20)
		if limit := h.fileStore.Limits().MaxFileBytes; limit > 0 && limit < maxFileSize {
			maxFileSize = limit
		}
		r.Body = http.MaxBytesReader(w, r.Body, maxFileSize+uploadFormOverhead)
		if err := r.ParseMultipartForm(maxFileSize); err != nil {
			var tooLarge *http.MaxBytesError
			if errors.As(err, &tooLarge) {
				return nil, errFileTooLarge(maxFileSize)
			}
			slog.Warn("failed to parse multipart upload form",
				"request_id", models.GetRequestID(r.Context()),
				"error", err,
			)
			return nil, bodyReadRefusal(err, "invalid_form", "Invalid multipart form data")
		}

		file, header, err := r.FormFile("file")
		if err != nil {
			return nil, models.ErrBadRequest("missing_file", "file is required")
		}
		defer file.Close()

		purpose := r.FormValue("purpose")
		if purpose == "" {
			return nil, models.ErrBadRequest("missing_purpose", "purpose is required")
		}
		if len(purpose) > maxUploadPurposeBytes {
			return nil, models.ErrBadRequest("invalid_purpose", "purpose must be at most "+strconv.Itoa(maxUploadPurposeBytes)+" bytes")
		}
		if len(header.Filename) > maxUploadFilenameBytes {
			return nil, models.ErrBadRequest("invalid_filename", "the file name must be at most "+strconv.Itoa(maxUploadFilenameBytes)+" bytes")
		}

		fileData, err := io.ReadAll(io.LimitReader(file, maxFileSize+1))
		if err != nil {
			return nil, models.ErrBadRequest("read_error", "Failed to read file")
		}
		if int64(len(fileData)) > maxFileSize {
			return nil, errFileTooLarge(maxFileSize)
		}
		meta, err := h.fileStore.UploadErr(orgID, header.Filename, purpose, fileData)
		switch {
		case errors.Is(err, files.ErrFileTooLarge):
			return nil, errFileTooLarge(h.fileStore.Limits().MaxFileBytes)
		case errors.Is(err, files.ErrOrgStorageFull):
			return nil, &models.APIError{
				Status:  http.StatusRequestEntityTooLarge,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "file_storage_full",
				Message: "Your organization's stored files would exceed " + readableSize(h.fileStore.Limits().MaxOrgBytes) + "; delete files" + orWaitForExpiry(h.fileStore),
			}
		case errors.Is(err, files.ErrTooManyFiles):
			return nil, &models.APIError{
				Status:  http.StatusRequestEntityTooLarge,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "file_storage_full",
				Message: "Your organization has " + strconv.Itoa(h.fileStore.Limits().MaxOrgFiles) + " stored files, the most this gateway keeps; delete files",
			}
		case errors.Is(err, files.ErrStorageFull):
			return nil, &models.APIError{
				Status:  http.StatusInsufficientStorage,
				Type:    models.ErrTypeServer,
				Code:    "file_storage_full",
				Message: "This gateway has no room for another file; delete files, or ask its operator for more room",
			}
		case err != nil:
			return nil, storeUnavailableAPIError("file", err)
		}
		return meta, nil
	})
}

// ListFiles handles GET /v1/files.
func (h *Handlers) ListFiles(w http.ResponseWriter, r *http.Request) {
	purpose := r.URL.Query().Get("purpose")
	h.serveFiles(w, r, "files.list", func(orgID string) (any, error) {
		list, err := h.fileStore.ListErr(orgID, purpose)
		if err != nil {
			return nil, storeUnavailableAPIError("file", err)
		}
		if list == nil {
			list = []models.FileObject{}
		}
		return models.FileListResponse{Object: "list", Data: list}, nil
	})
}

// GetFile handles GET /v1/files/{file_id}.
func (h *Handlers) GetFile(w http.ResponseWriter, r *http.Request) {
	fileID := r.URL.Query().Get("file_id")
	if fileID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_file_id", "file_id is required"))
		return
	}
	h.serveFiles(w, r, "files.get", func(orgID string) (any, error) {
		// Another org's file answers 404, the same as a missing one.
		meta, err := h.fileStore.MetaErr(fileID, orgID)
		if err != nil {
			return nil, storeUnavailableAPIError("file", err)
		}
		if meta == nil {
			return nil, errFileNotFound()
		}
		return *meta, nil
	})
}

// GetFileContent handles GET /v1/files/{file_id}/content.
func (h *Handlers) GetFileContent(w http.ResponseWriter, r *http.Request) {
	fileID := r.URL.Query().Get("file_id")
	if fileID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_file_id", "file_id is required"))
		return
	}
	h.serveFiles(w, r, "files.content", func(orgID string) (any, error) {
		// Another org's file answers 404, the same as a missing one.
		file, err := h.fileStore.OpenErr(fileID, orgID)
		if errors.Is(err, statedir.ErrDamaged) {
			return nil, damagedAPIError("file_damaged", "The content of this file is damaged on the gateway's disk; delete the file and upload it again", err)
		}
		if err != nil {
			return nil, storeUnavailableAPIError("file", err)
		}
		if file == nil {
			return nil, errFileNotFound()
		}
		return file, nil
	})
}

// DeleteFile handles DELETE /v1/files/{file_id}.
func (h *Handlers) DeleteFile(w http.ResponseWriter, r *http.Request) {
	fileID := r.URL.Query().Get("file_id")
	if fileID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_file_id", "file_id is required"))
		return
	}
	h.serveFiles(w, r, "files.delete", func(orgID string) (any, error) {
		// Another org's file answers 404, the same as a missing one.
		deleted, err := h.fileStore.DeleteErr(fileID, orgID)
		if err != nil {
			return nil, storeUnavailableAPIError("file", err)
		}
		if !deleted {
			return nil, errFileNotFound()
		}
		return models.FileDeleteResponse{ID: fileID, Object: "file", Deleted: true}, nil
	})
}
