"""The CWICR ranker can embed through an OpenAI-compatible API instead of FlagEmbedding.

The local encoder needs the ``[semantic]`` extra (torch) and a model of several
hundred megabytes, which the Docker images leave out. ``cwicr_embedding_api_url``
points the ranker at an embeddings endpoint serving BAAI/bge-m3 instead.

What these tests hold:

* the remote encoder answers the same ``encode()`` call, with the same keys;
* an unusable answer (wrong dimension, wrong count, bad key, outage) is a
  ``RuntimeError`` with a message that names the host and never the key;
* with the URL unset nothing changes, and the key never reaches a log or a repr;
* a query without a sparse vector still searches, on the dense vectors alone.

Every case builds ``Settings(_env_file=None, ...)`` so a developer's ``.env``
cannot supply a value and make the file describe the machine.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.modules.costs import qdrant_adapter
from app.modules.costs.remote_encoder import (
    MAX_BATCH,
    RemoteBgeM3Encoder,
    embeddings_endpoint,
    remote_encoder_configured,
)

KEY = "sk-or-test-SECRET-0123456789"
DIM = 1024


def _vec(seed: float) -> list[float]:
    return [seed] * DIM


def _ok_handler(calls: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        inputs = json.loads(request.content)["input"]
        # Reverse order on purpose: the encoder must sort by ``index``.
        data = [{"index": i, "embedding": _vec(float(i))} for i in range(len(inputs))]
        return httpx.Response(200, json={"data": list(reversed(data))})

    return handler


def _encoder(handler, **kw: Any) -> RemoteBgeM3Encoder:
    return RemoteBgeM3Encoder(
        url="https://openrouter.ai/api/v1",
        api_key=KEY,
        model="baai/bge-m3",
        expected_dim=DIM,
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
        **kw,
    )


def test_endpoint_accepts_a_base_url_or_the_full_endpoint() -> None:
    assert embeddings_endpoint("https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1/embeddings"
    assert embeddings_endpoint("https://openrouter.ai/api/v1/") == "https://openrouter.ai/api/v1/embeddings"
    assert embeddings_endpoint("https://h/v1/embeddings") == "https://h/v1/embeddings"


def test_encode_returns_the_flagembedding_shape_with_empty_sparse() -> None:
    calls: list[httpx.Request] = []
    out = _encoder(_ok_handler(calls)).encode(["a", "b", "c"], return_dense=True, return_sparse=True)
    assert [v[0] for v in out["dense_vecs"]] == [0.0, 1.0, 2.0]  # re-ordered by index
    assert out["lexical_weights"] == [{}, {}, {}]
    body = json.loads(calls[0].content)
    assert body["model"] == "baai/bge-m3"
    assert calls[0].headers["authorization"] == f"Bearer {KEY}"


def test_large_inputs_are_split_into_batches() -> None:
    calls: list[httpx.Request] = []
    out = _encoder(_ok_handler(calls)).encode([f"t{i}" for i in range(MAX_BATCH * 2 + 5)])
    assert len(out["dense_vecs"]) == MAX_BATCH * 2 + 5
    assert [len(json.loads(c.content)["input"]) for c in calls] == [MAX_BATCH, MAX_BATCH, 5]


def test_blank_text_keeps_positions_aligned() -> None:
    calls: list[httpx.Request] = []
    _encoder(_ok_handler(calls)).encode(["", "x"])
    assert json.loads(calls[0].content)["input"] == [" ", "x"]


def test_no_input_makes_no_request() -> None:
    calls: list[httpx.Request] = []
    assert _encoder(_ok_handler(calls)).encode([]) == {"dense_vecs": [], "lexical_weights": []}
    assert calls == []


def test_a_wrong_dimension_is_refused_with_an_actionable_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 1536}]})

    with pytest.raises(RuntimeError, match=r"1536-dimension.*1024.*BAAI/bge-m3"):
        _encoder(handler).encode(["x"])


def test_a_short_answer_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": _vec(0.0)}]})

    with pytest.raises(RuntimeError, match="1 vectors for 2 inputs"):
        _encoder(handler).encode(["x", "y"])


def test_an_unreadable_answer_is_refused() -> None:
    with pytest.raises(RuntimeError, match="unreadable"):
        _encoder(lambda r: httpx.Response(200, text="<html>")).encode(["x"])


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_key_fails_at_once_without_retrying(status: int) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json={"error": {"message": f"bad key {KEY}"}})

    with pytest.raises(RuntimeError, match="rejected the API key") as info:
        _encoder(handler).encode(["x"])
    assert len(calls) == 1
    assert KEY not in str(info.value)  # the provider's body is not echoed


def test_a_transient_error_is_retried_then_succeeds() -> None:
    state = {"n": 0}
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] < 3:
            return httpx.Response(429 if state["n"] == 1 else 503)
        return _ok_handler(calls)(request)

    assert len(_encoder(handler).encode(["x"])["dense_vecs"]) == 1
    assert state["n"] == 3


def test_a_persistent_outage_raises_runtimeerror_naming_the_host() -> None:
    with pytest.raises(RuntimeError, match=r"openrouter\.ai unavailable: HTTP 503") as info:
        _encoder(lambda r: httpx.Response(503)).encode(["x"])
    assert KEY not in str(info.value)


def test_a_timeout_raises_runtimeerror() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(RuntimeError, match="timed out"):
        _encoder(handler).encode(["x"])


def test_the_key_never_reaches_repr_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    enc = _encoder(_ok_handler([]))
    with caplog.at_level(logging.DEBUG):
        enc.encode(["x"])
    assert KEY not in repr(enc)
    assert KEY not in caplog.text
    assert "openrouter.ai" in repr(enc)


# ── settings and adapter wiring ──────────────────────────────────────────


def test_the_feature_is_off_by_default() -> None:
    s = Settings(_env_file=None)
    assert s.cwicr_embedding_api_url == ""
    assert remote_encoder_configured(s) is False


def test_settings_read_the_bare_and_the_prefixed_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CWICR_EMBEDDING_API_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OE_CWICR_EMBEDDING_API_KEY", KEY)
    s = Settings(_env_file=None)
    assert remote_encoder_configured(s) is True
    assert s.cwicr_embedding_api_model == "baai/bge-m3"
    assert s.cwicr_embedding_api_key is not None and s.cwicr_embedding_api_key.get_secret_value() == KEY
    assert KEY not in repr(s.cwicr_embedding_api_key)  # SecretStr masks it


@pytest.fixture
def _fresh_encoder(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(qdrant_adapter, "_encoder", None)
    monkeypatch.setattr("app.core.processes.matching.matching_model_allowed", lambda _pid: True)
    yield
    qdrant_adapter._encoder = None


def test_get_encoder_uses_the_remote_encoder_without_flagembedding(
    monkeypatch: pytest.MonkeyPatch, _fresh_encoder: None
) -> None:
    s = Settings(_env_file=None, cwicr_embedding_api_url="https://openrouter.ai/api/v1", cwicr_embedding_api_key=KEY)
    monkeypatch.setattr(qdrant_adapter, "get_settings", lambda: s)
    monkeypatch.setitem(__import__("sys").modules, "FlagEmbedding", None)  # an import would raise ImportError
    enc = qdrant_adapter._get_encoder()
    assert isinstance(enc, RemoteBgeM3Encoder)
    assert qdrant_adapter._get_encoder() is enc  # singleton


def test_get_encoder_still_reports_a_missing_extra_when_the_url_is_unset(
    monkeypatch: pytest.MonkeyPatch, _fresh_encoder: None
) -> None:
    monkeypatch.setattr(qdrant_adapter, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setitem(__import__("sys").modules, "FlagEmbedding", None)
    with pytest.raises(RuntimeError, match="FlagEmbedding is not installed"):
        qdrant_adapter._get_encoder()


def test_the_switched_off_ranker_is_still_honoured_with_a_remote_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings(_env_file=None, cwicr_embedding_api_url="https://openrouter.ai/api/v1")
    monkeypatch.setattr(qdrant_adapter, "get_settings", lambda: s)
    monkeypatch.setattr(qdrant_adapter, "_encoder", None)
    monkeypatch.setattr("app.core.processes.matching.matching_model_allowed", lambda _pid: False)
    with pytest.raises(RuntimeError):
        qdrant_adapter._get_encoder()


def test_encode_turns_empty_lexical_weights_into_empty_sparse_vectors(monkeypatch: pytest.MonkeyPatch) -> None:
    enc = _encoder(_ok_handler([]))
    monkeypatch.setattr(qdrant_adapter, "_get_encoder", lambda: enc)
    out = qdrant_adapter._encode(["a", "b"])
    assert len(out["dense"]) == 2 and len(out["dense"][0]) == DIM
    assert all(not sv.indices for sv in out["sparse"])


@pytest.mark.parametrize("with_sparse", [False, True])
async def test_search_skips_the_sparse_prefetch_only_when_there_is_none(
    monkeypatch: pytest.MonkeyPatch, with_sparse: bool
) -> None:
    from qdrant_client.http.models import SparseVector

    sparse = SparseVector(indices=[1, 2], values=[0.5, 0.5]) if with_sparse else SparseVector(indices=[], values=[])
    monkeypatch.setattr(
        qdrant_adapter,
        "_encode",
        lambda texts, **kw: {"dense": [_vec(0.1)] * len(texts), "sparse": [sparse] * len(texts)},
    )
    monkeypatch.setattr(qdrant_adapter, "_collection_vectors", lambda _c: frozenset({"dense", "sparse"}))
    monkeypatch.setattr(qdrant_adapter, "country_to_collection", lambda _c: "cwicr_en_v3")

    seen: dict[str, Any] = {}

    class _Client:
        def query_points(self, **kw: Any) -> Any:
            seen.update(kw)
            return type("R", (), {"points": []})()

    monkeypatch.setattr(qdrant_adapter, "_get_client", lambda: _Client())
    await qdrant_adapter.search(country="US", core_query="concrete wall C30/37")
    using = [p.using for p in seen["prefetch"]]
    assert using == (["dense", "sparse"] if with_sparse else ["dense"])
