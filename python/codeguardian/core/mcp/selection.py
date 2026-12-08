"""Bounded, explainable tool selection over the admitted MCP catalog.

The cap is the point. Tool-selection accuracy is above 90% while the
candidate pool stays under roughly thirty tools and collapses toward
13% as the pool grows. A flat ``list_tools()`` across every configured
server reproduces that collapse in the tool dimension, exactly as
implicit skill routing collapsed in Phase 12. An agent therefore never
sees more than ``max_tools`` schemas, and which ones it saw is recorded.

Three stages, each with a fallback:

1. **Seed.** Deterministic lexical overlap over the qualified name and
   the description, optionally blended with a local embedding cosine.
   The embedding stage is flag-gated and degrades to lexical-only when
   ``fastembed`` is unavailable, recording the skip rather than raising.
2. **Rerank.** Optional cross-encoder over the seeded candidates,
   reusing the Phase 12 ``Reranker``. It degrades to passthrough on any
   failure; the stage log distinguishes a real rerank from a passthrough
   by the ``reason`` the reranker stamps on scored items.
3. **Hydrate.** Budget-aware body loading, reusing the Phase 12
   ``hydrate`` and its token counter.

**No Personalized PageRank.** PPR propagates score along typed edges.
MCP tools carry no dependency edges in v1, so there is no graph to walk.
Claiming PPR here would be reuse theater. When a tool dependency graph
exists, this is the stage it plugs into.

Embeddings are cached by ``(qualified id, description hash)``. A server
that rewrites a tool's description invalidates its own cache entry, so a
changed tool cannot ride a stale vector.
"""

from __future__ import annotations

import json
import math
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from codeguardian.core.errors import CodeGuardianError
from codeguardian.core.skills.hydrator import DEFAULT_TOKEN_COUNTER, hydrate
from codeguardian.core.skills.types import RetrievalBundle, RetrievalItem

from .catalog import ToolCatalog
from .types import CatalogEntry

__all__ = ["SelectionPolicy", "ToolSelector", "tool_body"]

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NAME_WEIGHT = 0.65
_DESC_WEIGHT = 0.35


def _tokens(text: str) -> frozenset[str]:
    """Return the lowercase alphanumeric token set of ``text``."""
    return frozenset(_TOKEN_RE.findall(text.lower()))


def tool_body(entry: CatalogEntry) -> str:
    """Return the text a model needs in order to call ``entry``.

    The qualified identity comes first so a selected item is addressable
    without a second lookup, then the description, then the input schema.
    """
    schema = (
        json.dumps(dict(entry.input_schema), sort_keys=True, ensure_ascii=False)
        if entry.input_schema
        else "{}"
    )
    return f"{entry.identity.qualified}\n{entry.description}\n{schema}"


def _lexical_score(
    query: frozenset[str], name: frozenset[str], description: frozenset[str]
) -> float:
    """Return a deterministic relevance score in the range 0 to 1."""
    if not query:
        return 0.0
    name_hit = len(query & name) / len(query)
    desc_hit = len(query & description) / len(query)
    return _NAME_WEIGHT * name_hit + _DESC_WEIGHT * desc_hit


def _cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """Return cosine similarity, or 0.0 for a degenerate vector."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


@dataclass(frozen=True, slots=True)
class SelectionPolicy:
    """Bounds and stage flags for one selector.

    Attributes:
        max_tools: Hard ceiling on schemas offered to a model.
        token_budget: Hydration budget across the selected bodies.
        reranker_enabled: Run the cross-encoder stage.
        embedding_enabled: Blend a local embedding cosine into the seed.
        embedding_weight: Blend weight for the embedding signal.
        embedding_cache_size: LRU bound on cached tool vectors.
    """

    max_tools: int = 12
    token_budget: int = 2000
    reranker_enabled: bool = False
    embedding_enabled: bool = False
    embedding_weight: float = 0.5
    embedding_cache_size: int = 512

    def __post_init__(self) -> None:
        if self.max_tools < 1:
            raise ValueError("SelectionPolicy.max_tools must be >= 1")
        if self.token_budget < 1:
            raise ValueError("SelectionPolicy.token_budget must be >= 1")
        if not 0.0 <= self.embedding_weight <= 1.0:
            raise ValueError("embedding_weight must be between 0 and 1")
        if self.embedding_cache_size < 1:
            raise ValueError("embedding_cache_size must be >= 1")


class ToolSelector:
    """Select a bounded, relevant subset of admitted MCP tools.

    Args:
        catalog: The admitted-tool catalog. Only admitted entries are
            ever candidates; an unadmitted tool cannot be selected.
        policy: Bounds and stage flags.
        reranker: Optional injected cross-encoder, for tests.
        embedder: Optional injected embedding provider, for tests.
    """

    def __init__(
        self,
        catalog: ToolCatalog,
        *,
        policy: SelectionPolicy | None = None,
        reranker: Any | None = None,
        embedder: Any | None = None,
        health: Callable[[str], Any] | None = None,
    ) -> None:
        self._catalog = catalog
        self._policy = policy or SelectionPolicy()
        self._reranker = reranker
        self._embedder = embedder
        self._health = health
        self._vectors: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()

    @property
    def policy(self) -> SelectionPolicy:
        """Return the active selection policy."""
        return self._policy

    async def select(
        self,
        query: str,
        *,
        server: str | None = None,
        limit: int | None = None,
    ) -> RetrievalBundle:
        """Return at most ``max_tools`` relevant admitted tools.

        Never raises on a degraded stage. An empty result is tagged so a
        caller can distinguish an empty catalog from an empty query from
        a threshold that matched nothing.
        """
        # `limit or default` treated 0 as falsy, so limit=0 fell through
        # to the policy cap and the limit_zero stage was unreachable.
        requested = self._policy.max_tools if limit is None else limit
        cap = min(requested, self._policy.max_tools)
        if cap < 1:
            return RetrievalBundle(stages_run=("limit_zero",))
        entries = self._catalog.list_admitted(server)
        if not entries:
            return RetrievalBundle(stages_run=("catalog_empty",))
        entries, degraded = self._exclude_degraded(entries)
        if not entries:
            return RetrievalBundle(stages_run=("all_servers_degraded",))
        query_tokens = _tokens(query)
        if not query_tokens:
            return RetrievalBundle(stages_run=("query_empty",))

        stages: list[str] = ["seed_lexical"]
        if degraded:
            stages.append("degraded_skipped")
        fallback = False
        name_tokens = {
            entry.identity.qualified: _tokens(
                f"{entry.identity.tool} {entry.identity.server}"
            )
            for entry in entries
        }
        desc_tokens = {
            entry.identity.qualified: _tokens(entry.description) for entry in entries
        }
        scores = {
            entry.identity.qualified: _lexical_score(
                query_tokens,
                name_tokens[entry.identity.qualified],
                desc_tokens[entry.identity.qualified],
            )
            for entry in entries
        }

        if self._policy.embedding_enabled:
            blended = await self._blend_embeddings(query, entries, scores)
            if blended is None:
                stages.append("seed_embedding_skipped")
                fallback = True
            else:
                scores = blended
                stages.append("seed_embedding")

        ordered = sorted(
            entries,
            key=lambda entry: (
                -scores[entry.identity.qualified],
                entry.identity.qualified,
            ),
        )
        fetch = min(len(ordered), max(cap * 3, cap + 2))
        candidates = ordered[:fetch]
        bodies = {entry.identity.qualified: tool_body(entry) for entry in candidates}
        items = tuple(
            RetrievalItem(
                name=entry.identity.qualified,
                score=scores[entry.identity.qualified],
                reason="seed",
                body=bodies[entry.identity.qualified],
                token_count=DEFAULT_TOKEN_COUNTER(bodies[entry.identity.qualified]),
            )
            for entry in candidates
        )

        if self._policy.reranker_enabled and len(items) >= 2:
            reranked = await self._rerank(query, items)
            if reranked is None:
                stages.append("rerank_skipped")
                fallback = True
            else:
                items = reranked
                stages.append("rerank")

        top = items[:cap]
        hydrated = hydrate(
            top,
            lambda name: bodies.get(name),
            token_budget=self._policy.token_budget,
            priority_order=None,
            token_counter=DEFAULT_TOKEN_COUNTER,
        )
        kept = tuple(item for item in hydrated.items if item.body)
        return RetrievalBundle(
            items=kept,
            truncated=hydrated.truncated or len(kept) < len(top),
            truncation_strategy=hydrated.truncation_strategy,
            total_tokens=hydrated.total_tokens,
            stages_run=(*stages, "hydrate"),
            fallback_used=fallback,
        )

    def _exclude_degraded(
        self, entries: tuple[CatalogEntry, ...]
    ) -> tuple[tuple[CatalogEntry, ...], tuple[str, ...]]:
        """Drop tools whose server the pool has classified as degraded.

        Selection is advisory; the session pool remains the enforcement
        point. A server in transient ``backoff`` is kept — it will recover,
        and hiding its tools during a brief blip would be worse than
        offering them. Only a persistent ``degraded`` classification is
        excluded.

        A health lookup that raises is treated as unknown and the server
        is kept. Excluding admitted tools because a health check failed
        would turn a diagnostic problem into a capability loss, and the
        pool still refuses the call if the server really is unreachable.
        """
        if self._health is None:
            return entries, ()
        verdicts: dict[str, bool] = {}
        degraded: list[str] = []
        kept: list[CatalogEntry] = []
        for entry in entries:
            name = entry.identity.server
            if name not in verdicts:
                try:
                    report = self._health(name)
                    state = str(getattr(report, "state", ""))
                except (CodeGuardianError, RuntimeError, ValueError, TypeError):
                    state = ""
                verdicts[name] = state == "degraded"
                if verdicts[name]:
                    degraded.append(name)
            if not verdicts[name]:
                kept.append(entry)
        return tuple(kept), tuple(sorted(degraded))

    async def _rerank(
        self, query: str, items: tuple[RetrievalItem, ...]
    ) -> tuple[RetrievalItem, ...] | None:
        """Run the cross-encoder, returning None when it passed through."""
        if self._reranker is None:
            from codeguardian.core.skills.reranker import Reranker

            self._reranker = Reranker()
        try:
            reranked = await self._reranker.rerank(query, items)
        except (CodeGuardianError, RuntimeError, ValueError, OSError):
            return None
        # The reranker stamps reason="reranked" only on items it scored.
        # Its absence means the model was unavailable or timed out.
        if not any(item.reason == "reranked" for item in reranked):
            return None
        return reranked

    async def _blend_embeddings(
        self,
        query: str,
        entries: tuple[CatalogEntry, ...],
        lexical: dict[str, float],
    ) -> dict[str, float] | None:
        """Blend embedding cosine into the lexical score, or return None."""
        if self._embedder is None:
            from codeguardian.core.skills.embeddings import EmbeddingProvider

            self._embedder = EmbeddingProvider()
        try:
            query_vector = tuple(await self._embedder.embed_text(query))
        except (CodeGuardianError, RuntimeError, ValueError, OSError):
            return None
        weight = self._policy.embedding_weight
        blended: dict[str, float] = {}
        for entry in entries:
            qualified = entry.identity.qualified
            vector = await self._vector_for(entry)
            if vector is None:
                blended[qualified] = lexical[qualified]
                continue
            similarity = (_cosine(query_vector, vector) + 1.0) / 2.0
            blended[qualified] = (1.0 - weight) * lexical[
                qualified
            ] + weight * similarity
        return blended

    async def _vector_for(self, entry: CatalogEntry) -> tuple[float, ...] | None:
        """Return a cached or freshly computed vector for one tool."""
        key = (entry.identity.qualified, entry.description_hash)
        cached = self._vectors.get(key)
        if cached is not None:
            self._vectors.move_to_end(key)
            return cached
        try:
            vector = tuple(await self._embedder.embed_text(tool_body(entry)))
        except (CodeGuardianError, RuntimeError, ValueError, OSError):
            return None
        self._vectors[key] = vector
        while len(self._vectors) > self._policy.embedding_cache_size:
            self._vectors.popitem(last=False)
        return vector
