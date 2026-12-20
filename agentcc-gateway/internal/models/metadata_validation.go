package models

import "context"

type metadataValidationKey struct{}

func WithMetadataValidationError(ctx context.Context, message string) context.Context {
	return context.WithValue(ctx, metadataValidationKey{}, message)
}
func MetadataValidationError(ctx context.Context) string {
	value, _ := ctx.Value(metadataValidationKey{}).(string)
	return value
}
