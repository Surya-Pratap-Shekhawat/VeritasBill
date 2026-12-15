"""Sentence embeddings for semantic retrieval of catalogue items.

`EmbeddingService` wraps `fastembed.TextEmbedding` running `BAAI/bge-small-en-v1.5` (ONNX, CPU).
The model is loaded lazily, once per process, behind a lock, so importing this module is cheap
and concurrent first calls never load it twice.

The vectors are only used to *rank retrieval candidates*. They never feed into prices,
tax or overcharge decisions. Embedding vectors are one of the two places where floats are
allowed (see CLAUDE.md, "Financial Precision").
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, Final

import numpy as np

if TYPE_CHECKING:
    from fastembed import TextEmbedding

MODEL_NAME: Final = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM: Final = 384  # must match `Vector(384)` on ReferenceItem.embedding
DEFAULT_BATCH_SIZE: Final = 64


class EmbeddingService:
    """Process-wide, thread-safe, lazily initialised embedding model.

    `EmbeddingService()` always returns the same instance. Use `get_embedding_service()`.
    """

    _instance: ClassVar[EmbeddingService | None] = None
    _instance_lock: ClassVar[threading.Lock] = threading.Lock()

    def __new__(cls) -> EmbeddingService:
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    instance = super().__new__(cls)
                    instance._model = None
                    instance._model_lock = threading.Lock()
                    # ONNX Runtime sessions are not documented as safe for concurrent `run`
                    # calls from many Python threads, so inference is serialised as well.
                    instance._infer_lock = threading.Lock()
                    cls._instance = instance
        return cls._instance

    _model: TextEmbedding | None
    _model_lock: threading.Lock
    _infer_lock: threading.Lock

    @property
    def model_name(self) -> str:
        return MODEL_NAME

    @property
    def dimension(self) -> int:
        return EMBEDDING_DIM

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def _get_model(self) -> TextEmbedding:
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    from fastembed import TextEmbedding  # heavy import, deferred on purpose

                    self._model = TextEmbedding(model_name=MODEL_NAME)
        return self._model

    def embed_texts(
        self, texts: Sequence[str], *, batch_size: int = DEFAULT_BATCH_SIZE
    ) -> list[list[float]]:
        """Embed `texts` into L2-normalised 384-dim vectors, in input order. Blocking (CPU)."""
        if isinstance(texts, str):
            raise TypeError("embed_texts expects a sequence of strings, not a single string")
        if not texts:
            return []
        for i, text in enumerate(texts):
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"text at index {i} is empty or not a string")

        model = self._get_model()
        with self._infer_lock:
            raw = list(model.embed(list(texts), batch_size=batch_size))

        matrix = np.asarray(raw, dtype=np.float32)
        if matrix.shape != (len(texts), EMBEDDING_DIM):
            raise RuntimeError(
                f"{MODEL_NAME} returned shape {matrix.shape}, "
                f"expected ({len(texts)}, {EMBEDDING_DIM})"
            )
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        if np.any(norms == 0) or not np.all(np.isfinite(matrix)):
            raise RuntimeError(f"{MODEL_NAME} returned a zero or non-finite embedding")
        matrix = matrix / norms
        return [[float(x) for x in row] for row in matrix]

    def embed_text(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]

    async def aembed_texts(
        self, texts: Sequence[str], *, batch_size: int = DEFAULT_BATCH_SIZE
    ) -> list[list[float]]:
        """Async wrapper: runs inference in a worker thread so the event loop never blocks."""
        return await asyncio.to_thread(self.embed_texts, list(texts), batch_size=batch_size)

    async def aembed_text(self, text: str) -> list[float]:
        return (await self.aembed_texts([text]))[0]


def get_embedding_service() -> EmbeddingService:
    return EmbeddingService()
