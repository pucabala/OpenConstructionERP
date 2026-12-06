# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Optional remote BGE-M3 encoder for the CWICR ranker.

The CWICR match path embeds every query with BAAI/bge-m3. Locally that means
the ``[semantic]`` extra (FlagEmbedding and torch) and a model of several
hundred megabytes, which the Docker images deliberately leave out. A host that
cannot or does not want to carry them can instead point the ranker at an
OpenAI-compatible ``/embeddings`` endpoint that serves the same model
(OpenRouter ``baai/bge-m3``, DeepInfra, a self-hosted vLLM, ...).

Contract
--------

:class:`RemoteBgeM3Encoder` answers the one call the adapter makes on the local
model, ``encode(texts, return_dense=..., return_sparse=..., ...)``, and returns
the same dict shape: ``dense_vecs`` and ``lexical_weights``. An embeddings API
has no sparse output, so ``lexical_weights`` is one empty mapping per input and
the callers treat an empty sparse vector as "no sparse signal" (the hybrid
search then runs dense plus resources only).

The feature is off unless ``cwicr_embedding_api_url`` is set, and nothing here
is imported on the local path.

Failure handling
----------------

Every failure raises :class:`RuntimeError`, the exception type the adapter's
callers already turn into a "ranker unavailable, suggestions are less precise"
answer. Messages name the endpoint host and the HTTP status. They never carry
the API key, the request texts, or the response body.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

# Inputs per request. OpenAI-compatible servers cap the batch size (2048 for
# OpenAI itself, often far less for self-hosted ones); 64 is safe everywhere
# and still amortises the round trip for the match wizard's batches.
MAX_BATCH = 64
# Total attempts per batch (first try + retries) for 429, 5xx and transport errors.
MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (1.0, 2.0)
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})


def embeddings_endpoint(url: str) -> str:
    """Return the full ``/embeddings`` URL for a configured base URL or endpoint."""
    clean = url.strip().rstrip("/")
    return clean if clean.endswith("/embeddings") else f"{clean}/embeddings"


def remote_encoder_configured(settings: Any) -> bool:
    """True when the settings ask for the remote encoder."""
    return bool(str(getattr(settings, "cwicr_embedding_api_url", "") or "").strip())


def _secret(value: Any) -> str:
    """The plain string behind a ``SecretStr`` or a ``str``; empty when unset."""
    if value is None:
        return ""
    getter = getattr(value, "get_secret_value", None)
    return str(getter() if callable(getter) else value)


class RemoteBgeM3Encoder:
    """BGE-M3 dense embeddings from an OpenAI-compatible ``/embeddings`` API."""

    def __init__(
        self,
        *,
        url: str,
        api_key: str,
        model: str,
        expected_dim: int,
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        self._endpoint = embeddings_endpoint(url)
        self._host = urlparse(self._endpoint).netloc or "embedding API"
        self._api_key = api_key
        self._model = model
        self._expected_dim = int(expected_dim)
        self._timeout = float(timeout)
        self._transport = transport
        self._sleep = sleep

    @classmethod
    def from_settings(cls, settings: Any) -> RemoteBgeM3Encoder:
        return cls(
            url=str(settings.cwicr_embedding_api_url),
            api_key=_secret(getattr(settings, "cwicr_embedding_api_key", None)),
            model=str(getattr(settings, "cwicr_embedding_api_model", "") or "baai/bge-m3"),
            expected_dim=int(getattr(settings, "cwicr_embedding_dim", 1024)),
            timeout=float(getattr(settings, "cwicr_embedding_api_timeout_seconds", 20.0)),
        )

    def __repr__(self) -> str:  # the key must never reach a log line through repr()
        return f"RemoteBgeM3Encoder(host={self._host!r}, model={self._model!r})"

    @property
    def model(self) -> str:
        return self._model

    @property
    def host(self) -> str:
        return self._host

    # ── the FlagEmbedding-shaped call ────────────────────────────────────

    def encode(
        self,
        texts: list[str],
        *,
        return_dense: bool = True,
        return_sparse: bool = True,
        return_colbert_vecs: bool = False,
        **_ignored: Any,
    ) -> dict[str, Any]:
        """Embed ``texts``; same keys as ``BGEM3FlagModel.encode``, sparse always empty."""
        if not texts:
            return {"dense_vecs": [], "lexical_weights": []}
        # An empty string is rejected by several servers. A blank query carries no
        # signal anyway, so one space keeps the batch positions aligned.
        clean = [t if t and t.strip() else " " for t in texts]
        dense: list[list[float]] = []
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            for start in range(0, len(clean), MAX_BATCH):
                dense.extend(self._embed_batch(client, clean[start : start + MAX_BATCH]))
        return {"dense_vecs": dense, "lexical_weights": [{} for _ in dense]}

    # ── internals ────────────────────────────────────────────────────────

    def _embed_batch(self, client: httpx.Client, batch: list[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = {"model": self._model, "input": batch, "encoding_format": "float"}

        last = "no response"
        for attempt in range(MAX_ATTEMPTS):
            if attempt:
                self._sleep(_BACKOFF_SECONDS[min(attempt - 1, len(_BACKOFF_SECONDS) - 1)])
            try:
                response = client.post(self._endpoint, headers=headers, json=body)
            except httpx.TimeoutException:
                last = "timed out"
                continue
            except httpx.HTTPError as exc:
                last = f"connection failed ({type(exc).__name__})"
                continue
            if response.status_code in _RETRYABLE_STATUS:
                last = f"HTTP {response.status_code}"
                continue
            if response.status_code in (401, 403):
                raise RuntimeError(
                    f"CWICR embedding API {self._host} rejected the API key (HTTP {response.status_code})."
                )
            if response.status_code >= 400:
                raise RuntimeError(f"CWICR embedding API {self._host} answered HTTP {response.status_code}.")
            return self._parse(response, len(batch))

        raise RuntimeError(f"CWICR embedding API {self._host} unavailable: {last}.")

    def _parse(self, response: httpx.Response, expected: int) -> list[list[float]]:
        try:
            rows = response.json()["data"]
            ordered = sorted(rows, key=lambda row: row.get("index", 0))
            vectors = [[float(x) for x in row["embedding"]] for row in ordered]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"CWICR embedding API {self._host} returned an unreadable response.") from exc
        if len(vectors) != expected:
            raise RuntimeError(
                f"CWICR embedding API {self._host} returned {len(vectors)} vectors for {expected} inputs."
            )
        for vec in vectors:
            if len(vec) != self._expected_dim:
                raise RuntimeError(
                    f"CWICR embedding API {self._host} returned {len(vec)}-dimension vectors, "
                    f"but the CWICR collections hold {self._expected_dim}. Use a BAAI/bge-m3 model."
                )
        return vectors
