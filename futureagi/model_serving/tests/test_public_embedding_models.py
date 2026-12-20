"""Live compatibility tests: the checked Hub path must produce usable embeddings."""

import numpy as np
import pytest
from app.servable_models.external_models import HuggingFaceEmbeddingModel

# These download public models from the Hub, so CI leaves them out with
# `-m "not network"`.
pytestmark = pytest.mark.network


@pytest.mark.parametrize(
    ("model_id", "dimension"),
    [
        ("sentence-transformers/all-MiniLM-L6-v2", 384),
        ("sentence-transformers/all-mpnet-base-v2", 768),
        ("BAAI/bge-small-en-v1.5", 384),
    ],
)
def test_public_model_loads_and_embeds(model_id, dimension):
    wrapper = HuggingFaceEmbeddingModel(model=model_id)
    # A cache-only construction would not exercise the counted staging path.
    assert hasattr(wrapper.model, "_model_serving_staging_dir")

    texts = ["A cat sleeps on the sofa.", "The rocket entered orbit."]
    vectors = np.asarray(
        wrapper.postprocess(wrapper.forward(wrapper.preprocess(texts)))
    )
    assert vectors.shape == (len(texts), dimension)
    assert np.isfinite(vectors).all()
    assert (np.linalg.norm(vectors, axis=1) > 0).all()
    assert not np.allclose(vectors[0], vectors[1])
