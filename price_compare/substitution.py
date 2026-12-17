"""Explicit, auditable ingredient substitutions.

The matcher must never invent a replacement from a similar ingredient name.
This module therefore only operates on edges supplied by a caller (or read
from a persisted graph).  ``forbidden`` edges are retained as evidence, but
are excluded from suggestions unless a caller explicitly asks to inspect
them.

The public DTO accepts both the canonical ``source``/``target`` vocabulary
and the older ingredient-oriented aliases (``ingredient``/``substitute``),
which makes it safe to introduce alongside existing recipe data.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Any, Iterable, Literal, Mapping, Sequence
import unicodedata


SubstitutionRelation = Literal["equivalent", "degraded", "forbidden"]
SUBSTITUTION_RELATIONS = frozenset({"equivalent", "degraded", "forbidden"})

_RELATION_ALIASES = {
    "equivalent": "equivalent",
    "equal": "equivalent",
    "same": "equivalent",
    "degraded": "degraded",
    "acceptable_degraded": "degraded",
    "acceptable-degraded": "degraded",
    "degrade": "degraded",
    "forbidden": "forbidden",
    "disallowed": "forbidden",
    "blocked": "forbidden",
}


def _text(value: Any) -> str:
    """Return a normalized display string without changing its language."""

    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _key(value: Any) -> str:
    # Ignore spaces while preserving the original names for display.
    return "".join(_text(value).split()).casefold()


def _tokens(value: Any) -> tuple[str, ...]:
    """Normalize a token collection, retaining order and removing repeats."""

    if value is None or value == "":
        return ()
    if isinstance(value, str):
        values: Sequence[Any] = value.replace("|", ";").split(";")
    elif isinstance(value, (set, frozenset)):
        values = tuple(sorted(value, key=lambda item: (_key(item), _text(item))))
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = (value,)
    result: list[str] = []
    seen: set[str] = set()
    for value_item in values:
        item = _text(value_item)
        item_key = _key(item)
        if item and item_key not in seen:
            result.append(item)
            seen.add(item_key)
    return tuple(result)


def _number(value: Any, *, field: str, default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric, got {value!r}") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    return result


def _bool(value: Any, *, field: str, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = _key(value)
    if text in {"true", "yes", "y", "1", "required"}:
        return True
    if text in {"false", "no", "n", "0", "optional"}:
        return False
    raise ValueError(f"{field} must be boolean, got {value!r}")


def _alias_value(primary: Any, aliases: Mapping[str, Any], *, field: str) -> Any:
    """Resolve constructor aliases while rejecting contradictory values."""

    supplied = [] if primary is None else [primary]
    supplied.extend(value for value in aliases.values() if value is not None)
    if not supplied:
        return None
    first = supplied[0]
    if any(_text(value) != _text(first) for value in supplied[1:]):
        raise TypeError(f"conflicting aliases for {field}")
    return first


@dataclass(frozen=True, slots=True, init=False)
class SubstitutionEdge:
    """One explicit ingredient-to-ingredient substitution edge.

    ``quality_delta`` is relative to the requested ingredient: ``0`` means
    equivalent quality, while a negative value records a quality loss.  The
    value is descriptive rather than a probability and is never inferred by
    this module.
    """

    source: str
    target: str
    relation: SubstitutionRelation
    quality_delta: float
    rationale: str
    allergens: tuple[str, ...]
    hard_constraints: tuple[str, ...]
    requires_confirmation: bool
    price_delta: float | None
    evidence_refs: tuple[str, ...]

    def __init__(
        self,
        source: Any = None,
        target: Any = None,
        relation: Any = "equivalent",
        quality_delta: Any = 0.0,
        rationale: Any = "",
        allergens: Any = None,
        hard_constraints: Any = None,
        requires_confirmation: Any = None,
        price_delta: Any = None,
        evidence_refs: Any = (),
        *,
        ingredient: Any = None,
        substitute: Any = None,
        replacement: Any = None,
        from_ingredient: Any = None,
        to_ingredient: Any = None,
        kind: Any = None,
        status: Any = None,
        allergen_constraints: Any = None,
        constraints: Any = None,
        confirmation_required: Any = None,
    ) -> None:
        source_value = _alias_value(
            source,
            {"ingredient": ingredient, "from_ingredient": from_ingredient},
            field="source",
        )
        target_value = _alias_value(
            target,
            {
                "substitute": substitute,
                "replacement": replacement,
                "to_ingredient": to_ingredient,
            },
            field="target",
        )
        source_text = _text(source_value)
        target_text = _text(target_value)
        if not source_text:
            raise ValueError("source ingredient is required")
        if not target_text:
            raise ValueError("target ingredient is required")

        relation_value = relation if relation not in (None, "") else "equivalent"
        relation_aliases = [value for value in (kind, status) if value is not None]
        if relation_aliases:
            # ``relation`` has a default, so a non-default alias is allowed to
            # provide the value.  Contradictions are still rejected.
            if relation not in (None, "equivalent") and any(
                _key(value) != _key(relation) for value in relation_aliases
            ):
                raise TypeError("conflicting aliases for relation")
            relation_value = relation_aliases[0]
            if any(_key(value) != _key(relation_value) for value in relation_aliases[1:]):
                raise TypeError("conflicting aliases for relation")
        relation_key = _key(relation_value)
        relation_key = _RELATION_ALIASES.get(relation_key, relation_key)
        if relation_key not in SUBSTITUTION_RELATIONS:
            raise ValueError(f"unsupported substitution relation: {relation_value!r}")

        allergen_value = _alias_value(
            allergens,
            {"allergen_constraints": allergen_constraints},
            field="allergens",
        )
        constraint_value = _alias_value(
            hard_constraints,
            {"constraints": constraints},
            field="hard_constraints",
        )
        confirmation_value = _alias_value(
            requires_confirmation,
            {"confirmation_required": confirmation_required},
            field="requires_confirmation",
        )
        object.__setattr__(self, "source", source_text)
        object.__setattr__(self, "target", target_text)
        object.__setattr__(self, "relation", relation_key)
        object.__setattr__(
            self,
            "quality_delta",
            _number(quality_delta, field="quality_delta", default=0.0),
        )
        object.__setattr__(self, "rationale", _text(rationale))
        object.__setattr__(self, "allergens", _tokens(allergen_value))
        object.__setattr__(self, "hard_constraints", _tokens(constraint_value))
        object.__setattr__(
            self,
            "requires_confirmation",
            _bool(confirmation_value, field="requires_confirmation", default=True),
        )
        object.__setattr__(self, "price_delta", _number(price_delta, field="price_delta"))
        object.__setattr__(self, "evidence_refs", _tokens(evidence_refs))

    # Ingredient-oriented aliases used by existing recipe/basket consumers.
    @property
    def ingredient(self) -> str:
        return self.source

    @property
    def substitute(self) -> str:
        return self.target

    @property
    def replacement(self) -> str:
        return self.target

    @property
    def from_ingredient(self) -> str:
        return self.source

    @property
    def to_ingredient(self) -> str:
        return self.target

    @property
    def kind(self) -> SubstitutionRelation:
        return self.relation

    @property
    def confirmation_required(self) -> bool:
        return self.requires_confirmation

    @property
    def allergen_constraints(self) -> tuple[str, ...]:
        return self.allergens

    @property
    def constraints(self) -> tuple[str, ...]:
        return self.hard_constraints

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "quality_delta": self.quality_delta,
            "rationale": self.rationale,
            "allergens": list(self.allergens),
            # Keep the explicit constraint spelling for clients that model
            # allergens separately from ordinary product attributes.
            "allergen_constraints": list(self.allergens),
            "hard_constraints": list(self.hard_constraints),
            "requires_confirmation": self.requires_confirmation,
            "evidence_refs": list(self.evidence_refs),
        }
        if self.price_delta is not None:
            result["price_delta"] = self.price_delta
        return result

    as_dict = to_dict
    to_mapping = to_dict

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "SubstitutionEdge") -> "SubstitutionEdge":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise TypeError("substitution edge must be a mapping")
        return cls(
            source=value.get("source"),
            target=value.get("target"),
            relation=value.get("relation", value.get("kind", value.get("status", "equivalent"))),
            quality_delta=value.get("quality_delta", value.get("quality", 0.0)),
            rationale=value.get("rationale", value.get("reason", "")),
            allergens=value.get("allergens", value.get("allergen_constraints", ())),
            hard_constraints=value.get("hard_constraints", value.get("constraints", ())),
            requires_confirmation=value.get(
                "requires_confirmation", value.get("confirmation_required", True)
            ),
            price_delta=value.get("price_delta"),
            evidence_refs=value.get("evidence_refs", value.get("evidence", ())),
            ingredient=value.get("ingredient"),
            substitute=value.get("substitute", value.get("replacement")),
            from_ingredient=value.get("from_ingredient"),
            to_ingredient=value.get("to_ingredient"),
        )

    from_dict = from_mapping


def _edge(value: SubstitutionEdge | Mapping[str, Any]) -> SubstitutionEdge:
    return SubstitutionEdge.from_mapping(value)


def _edge_values(edges: Any) -> tuple[SubstitutionEdge, ...]:
    if isinstance(edges, SubstitutionGraph):
        return edges.edges
    if isinstance(edges, Mapping):
        if "edges" in edges:
            edges = edges["edges"]
        else:
            edges = (edges,)
    if edges is None:
        return ()
    if isinstance(edges, (str, bytes)):
        raise TypeError("substitution edges must be an iterable of edge mappings")
    return tuple(_edge(value) for value in edges)


def _blocked(value: Any) -> set[str]:
    return {_key(item) for item in _tokens(value)}


def filter_substitutions(
    edges: Iterable[SubstitutionEdge | Mapping[str, Any]] | SubstitutionGraph,
    ingredient: Any = None,
    *,
    source: Any = None,
    allowed_relations: Iterable[str] | None = None,
    excluded_allergens: Iterable[str] | None = None,
    allergens: Iterable[str] | None = None,
    blocked_constraints: Iterable[str] | None = None,
    hard_constraints: Iterable[str] | None = None,
    allow_degraded: bool = True,
    include_forbidden: bool = False,
    requires_confirmation: bool | None = None,
    confirmation_required: bool | None = None,
) -> list[SubstitutionEdge]:
    """Filter only explicit edges compatible with the supplied constraints.

    The source is directional: an edge from ``A`` to ``B`` never creates an
    implicit reverse edge from ``B`` to ``A``.  Allergen and hard-constraint
    arguments are *blocked* values; an edge carrying any one of them is
    removed.  ``forbidden`` edges are retained in the graph for auditability
    but require ``include_forbidden=True`` for inspection.
    """

    source_value = source if source is not None else ingredient
    source_key = _key(source_value) if source_value is not None else None
    relation_values = None
    if allowed_relations is not None:
        relation_values = set()
        relation_iterable = (allowed_relations,) if isinstance(allowed_relations, str) else allowed_relations
        for value in relation_iterable:
            relation_key = _RELATION_ALIASES.get(_key(value), _key(value))
            if relation_key not in SUBSTITUTION_RELATIONS:
                raise ValueError(f"unsupported substitution relation: {value!r}")
            relation_values.add(relation_key)
    if relation_values is None:
        relation_values = {"equivalent", "degraded"}
        if include_forbidden:
            relation_values.add("forbidden")
    if not allow_degraded:
        relation_values.discard("degraded")
    if not include_forbidden:
        relation_values.discard("forbidden")
    blocked_allergens = _blocked(excluded_allergens) | _blocked(allergens)
    blocked_hard = _blocked(blocked_constraints) | _blocked(hard_constraints)
    confirmation = (
        requires_confirmation
        if requires_confirmation is not None
        else confirmation_required
    )

    selected: list[SubstitutionEdge] = []
    for candidate in _edge_values(edges):
        if source_key is not None and _key(candidate.source) != source_key:
            continue
        if candidate.relation not in relation_values:
            continue
        if blocked_allergens & _blocked(candidate.allergens):
            continue
        if blocked_hard & _blocked(candidate.hard_constraints):
            continue
        if confirmation is not None and candidate.requires_confirmation != bool(confirmation):
            continue
        selected.append(candidate)
    # A caller may pass a set or an unordered mapping.  Canonical ordering
    # makes filtering deterministic before ranking is applied.
    return sorted(selected, key=_edge_identity_key)


def _edge_identity_key(edge: SubstitutionEdge) -> tuple[str, ...]:
    return (
        _key(edge.source),
        _key(edge.target),
        edge.relation,
        f"{edge.quality_delta:.12g}",
        _key(edge.rationale),
        tuple(_key(item) for item in edge.allergens),
        tuple(_key(item) for item in edge.hard_constraints),
        str(int(edge.requires_confirmation)),
        "" if edge.price_delta is None else f"{edge.price_delta:.12g}",
        tuple(_key(item) for item in edge.evidence_refs),
    )


def rank_substitutions(
    edges: Iterable[SubstitutionEdge | Mapping[str, Any]] | SubstitutionGraph,
    ingredient: Any = None,
    **filter_kwargs: Any,
) -> list[SubstitutionEdge]:
    """Return explicit candidates in a stable, quality-first order."""

    candidates = filter_substitutions(edges, ingredient, **filter_kwargs)
    relation_order = {"equivalent": 0, "degraded": 1, "forbidden": 2}

    def rank_key(edge: SubstitutionEdge) -> tuple[Any, ...]:
        # Higher quality delta is better; missing price is ranked after a
        # known price.  Every remaining field is a stable lexical tiebreaker.
        return (
            relation_order[edge.relation],
            -(edge.quality_delta or 0.0),
            int(edge.requires_confirmation),
            edge.price_delta is None,
            edge.price_delta if edge.price_delta is not None else 0.0,
            _key(edge.target),
            _key(edge.source),
            _key(edge.rationale),
            _edge_identity_key(edge),
        )

    return sorted(candidates, key=rank_key)


def suggest_substitutions(
    edges: Iterable[SubstitutionEdge | Mapping[str, Any]] | SubstitutionGraph,
    ingredient: Any,
    **filter_kwargs: Any,
) -> list[dict[str, Any]]:
    """Return ranked JSON-ready suggestions; no edge is inferred."""

    return [edge.to_dict() for edge in rank_substitutions(edges, ingredient, **filter_kwargs)]


# Descriptive aliases for callers that use the graph terminology.
filter_substitution_edges = filter_substitutions
rank_substitution_edges = rank_substitutions


@dataclass(frozen=True, slots=True, init=False)
class SubstitutionGraph:
    """An immutable collection of explicit substitution edges."""

    edges: tuple[SubstitutionEdge, ...]

    def __init__(self, edges: Iterable[SubstitutionEdge | Mapping[str, Any]] = ()) -> None:
        parsed = sorted(_edge_values(edges), key=_edge_identity_key)
        # Keep one copy of each edge, while preserving a stable order for
        # serialization and replay.
        unique: dict[tuple[str, ...], SubstitutionEdge] = {}
        for edge in parsed:
            unique.setdefault(_edge_identity_key(edge), edge)
        object.__setattr__(self, "edges", tuple(unique[key] for key in sorted(unique)))

    def __iter__(self):
        return iter(self.edges)

    def __len__(self) -> int:
        return len(self.edges)

    def to_dict(self) -> dict[str, Any]:
        return {"edges": [edge.to_dict() for edge in self.edges]}

    as_dict = to_dict

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "SubstitutionGraph") -> "SubstitutionGraph":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise TypeError("substitution graph must be a mapping")
        return cls(value.get("edges", ()))

    from_dict = from_mapping

    def for_ingredient(self, ingredient: Any, **kwargs: Any) -> list[SubstitutionEdge]:
        return rank_substitutions(self.edges, ingredient, **kwargs)

    candidates = for_ingredient

    def add(self, edge: SubstitutionEdge | Mapping[str, Any]) -> "SubstitutionGraph":
        return SubstitutionGraph((*self.edges, _edge(edge)))


__all__ = [
    "SUBSTITUTION_RELATIONS",
    "SubstitutionEdge",
    "SubstitutionGraph",
    "SubstitutionRelation",
    "filter_substitutions",
    "filter_substitution_edges",
    "rank_substitutions",
    "rank_substitution_edges",
    "suggest_substitutions",
]
