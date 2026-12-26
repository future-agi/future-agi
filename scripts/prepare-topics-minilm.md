# Optional local embeddings for Topics

The worker can load [all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2) from an operator-managed read-only directory. The model is distributed under Apache 2.0. The preparation script and worker pin revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` and check both file digests. The weights and Python wheels stay outside the repository.

On a build host with Python 3.11 or later, fetch the two files once. The destination needs about 91 MB.

```sh
python3 scripts/prepare-topics-minilm.py /opt/topics/minilm
python3 scripts/prepare-topics-minilm.py --verify-only /opt/topics/minilm
```

Add the optional runtime to the worker image at build time. The Linux x86-64 worker on Python 3.11 was checked with `onnxruntime==1.23.2`, `flatbuffers==25.9.23` and the image's existing `tokenizers==0.22.2`. Use the worker's Python interpreter in the Dockerfile.

```dockerfile
RUN python -m pip install --no-cache-dir onnxruntime==1.23.2 flatbuffers==25.9.23
```

Mount the directory read-only on workers that serve `tasks_s` and `tasks_xl`, including embedded workers when applicable. Use the same path for API processes that compute a topic preview. For Compose the service fragment is

```yaml
volumes:
  - /opt/topics/minilm:/models:ro
environment:
  TOPICS_LOCAL_MODEL_DIR: /models
```

Keep the existing project opt-in, Insights license and feature flags. Basic mode does not make a paid provider call. Check that the project’s `embed_model` reads `onnx:minilm-l6-v2:1110a243` after initial discovery. The 384-dimensional output is attention-mask mean pooled and normalized. Without a valid local installation, an unpinned project tries internal serving, then lexical hashing in Basic mode. A project pinned to an unavailable model requires restoring the same weights or refitting before its new vectors can be compared safely.
