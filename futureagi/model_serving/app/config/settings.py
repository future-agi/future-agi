from app.servable_models import EmbeddingModel, ModelServing
from app.servable_models.embedding_models import (
    AudioEmbeddingModel,
    ImageEmbeddingModel,
    ImageTextEmbeddingModel,
    SynDataEmbeddingModel,
    TextEmbeddingModel,
)
from app.servable_models.external_models import (
    HuggingFaceEmbeddingModel,
    OpenAIEmbeddingModel,
)

SUPPORTED_MODELS = [
    "embedding",
    "text_embedding",
    "image_embedding",
    "audio_embedding",
    "image_text_embedding",
    "syn_data_embedding",
    "openai",
    "huggingface",
]

# Server-owned allowlist for the customer-selectable "huggingface" loader
# (POST /model/v1/infer/huggingface, model_params["model"]). Exact strings
# only; mirrored in model_hub/serializers/contracts.py APPROVED_HUGGINGFACE_EMBEDDING_MODELS.
APPROVED_HUGGINGFACE_MODELS = frozenset(
    {
        "all-mpnet-base-v2",
        "sentence-transformers/all-mpnet-base-v2",
        "all-MiniLM-L6-v2",
        "sentence-transformers/all-MiniLM-L6-v2",
    }
)

MODEL_NAME_TO_CLASS_MAPPING = {
    "embedding": EmbeddingModel,
    "text_embedding": TextEmbeddingModel,
    "image_embedding": ImageEmbeddingModel,
    "audio_embedding": AudioEmbeddingModel,
    "image_text_embedding": ImageTextEmbeddingModel,
    "syn_data_embedding": SynDataEmbeddingModel,
    "openai": OpenAIEmbeddingModel,
    "huggingface": HuggingFaceEmbeddingModel,
}
