"""Per-tenant and per-application configurable chunking, retrieval, skills, allowed types, and taxonomy facets.

Resolution order (later wins):
1. Built-in defaults
2. JSON ``defaults``
3. JSON ``tenants.<tenant_id>`` (tenant name, tenant skills catalog, tenant allowed file types, overrides)
4. JSON ``applications.<application_id>``
5. Runtime override saved for ``(tenant_id, application_id)`` or ``(tenant_id, "__tenant__")``.

A brand-new ``tenant_id`` or ``application_id`` therefore works immediately using the defaults.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any, Mapping

from sdk.errors import BadRequestError

from app.core.tenancy import DEFAULT_TENANT_ID

logger = logging.getLogger("app.ingestion.app_config")

WILDCARD = "*"
TENANT_SCOPE_APP_ID = "__tenant__"

DEFAULT_ALLOWED_TYPES: tuple[str, ...] = (
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".csv",
    ".tsv",
    ".txt",
    ".md",
    ".markdown",
    ".html",
    ".htm",
    ".json",
    ".jsonl",
    ".ndjson",
    ".xml",
    ".eml",
    ".rtf",
    ".log",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
)

DEFAULT_SKILLS: tuple[str, ...] = (
    "general",
    "troubleshooting",
    "configuration",
    "installation",
    "billing",
    "pricing",
    "security",
    "compliance",
    "api-integration",
)

BUILTIN_DEFAULTS: dict[str, Any] = {
    "tenant_name": "Default Enterprise Tenant",
    "skills": list(DEFAULT_SKILLS),
    "allowed_types": list(DEFAULT_ALLOWED_TYPES),
    "chunking": {
        "chunk_size": 1000,
        "chunk_overlap": 200,
        "prepend_taxonomy_header_for_embedding": False,
        "structured_strategy": "headings_sections_subsections",
        "unstructured_strategy": "recursive_overlap",
    },
    "retrieval": {
        "top_k": 5,
        "min_score": 0.01,
        "expand_linked_documents": True,
        "two_stage_soft_fallback": True,
        "include_wildcard_documents": True,
        "wildcard_token": WILDCARD,
        "facet_match_boost": 0.12,
    },
    "auto_extraction": {
        "detect_language_from_content": True,
        "extract_facets_from_folder_path": True,
        "extract_facets_from_document_headers": True,
        "auto_detect_skills_from_content": True,
    },
    "facets": [
        {"key": "language", "label": "Language", "type": "keyword", "default": "en", "wildcard_enabled": True},
        {"key": "brand", "label": "Brand", "type": "keyword", "default": WILDCARD, "wildcard_enabled": True, "path_segment_index": 0},
        {"key": "series", "label": "Series", "type": "keyword", "default": WILDCARD, "wildcard_enabled": True, "path_segment_index": 1},
        {"key": "model", "label": "Model", "type": "keyword", "default": WILDCARD, "wildcard_enabled": True, "path_segment_index": 2},
        {"key": "technical_skills", "label": "Technical Skills", "type": "keyword_list", "default": [], "wildcard_enabled": False},
    ],
}

_ALLOWED_OVERRIDE_KEYS = {
    "name",
    "tenant_name",
    "description",
    "skills",
    "allowed_types",
    "chunking",
    "retrieval",
    "auto_extraction",
    "facets",
}


def normalize_extension(ext: str) -> str:
    clean = str(ext).strip().lower()
    if not clean:
        return ""
    return clean if clean.startswith(".") else f".{clean}"


@dataclass(frozen=True)
class FacetSpec:
    key: str
    label: str = ""
    type: str = "keyword"  # keyword | keyword_list
    default: Any = WILDCARD
    normalize: str = "lowercase"
    wildcard_enabled: bool = True
    allowed_values: tuple[str, ...] = ()
    path_segment_index: int | None = None
    indexed: bool = True

    @property
    def is_list(self) -> bool:
        return self.type == "keyword_list"


@dataclass(frozen=True)
class TenantConfig:
    """Tenant-level configuration resolved by ``tenant_id``."""

    tenant_id: str
    tenant_name: str
    description: str
    skills: tuple[str, ...]
    allowed_types: tuple[str, ...]
    vector_db_collection: str = ""

    def is_extension_allowed(self, filename: str) -> bool:
        if not self.allowed_types:
            return True
        name = filename.lower().strip()
        ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
        return ext in self.allowed_types

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "tenant_name": self.tenant_name,
            "description": self.description,
            "skills": list(self.skills),
            "allowed_types": list(self.allowed_types),
            "vector_db_collection": self.vector_db_collection or f"rag_chunks_{self.tenant_id}",
        }


@dataclass(frozen=True)
class ApplicationConfig:
    application_id: str
    name: str
    description: str
    chunk_size: int
    chunk_overlap: int
    prepend_taxonomy_header: bool
    top_k: int
    min_score: float
    expand_linked_documents: bool
    two_stage_soft_fallback: bool
    include_wildcard_documents: bool
    wildcard_token: str
    facet_match_boost: float
    detect_language: bool
    extract_from_path: bool
    extract_from_headers: bool
    facets: tuple[FacetSpec, ...] = field(default_factory=tuple)
    tenant_id: str = DEFAULT_TENANT_ID
    tenant_name: str = "Default Enterprise Tenant"
    skills: tuple[str, ...] = DEFAULT_SKILLS
    allowed_types: tuple[str, ...] = DEFAULT_ALLOWED_TYPES
    auto_detect_skills: bool = True
    structured_strategy: str = "headings_sections_subsections"
    unstructured_strategy: str = "recursive_overlap"

    def facet(self, key: str) -> FacetSpec | None:
        return next((f for f in self.facets if f.key == key), None)

    def facet_keys(self) -> list[str]:
        return [f.key for f in self.facets if f.indexed]

    def is_extension_allowed(self, filename: str) -> bool:
        if not self.allowed_types:
            return True
        name = filename.lower().strip()
        ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
        return ext in self.allowed_types

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "tenant_name": self.tenant_name,
            "application_id": self.application_id,
            "name": self.name,
            "description": self.description,
            "skills": list(self.skills),
            "allowed_types": list(self.allowed_types),
            "chunking": {
                "chunk_size": self.chunk_size,
                "chunk_overlap": self.chunk_overlap,
                "prepend_taxonomy_header_for_embedding": self.prepend_taxonomy_header,
                "structured_strategy": self.structured_strategy,
                "unstructured_strategy": self.unstructured_strategy,
            },
            "retrieval": {
                "top_k": self.top_k,
                "min_score": self.min_score,
                "expand_linked_documents": self.expand_linked_documents,
                "two_stage_soft_fallback": self.two_stage_soft_fallback,
                "include_wildcard_documents": self.include_wildcard_documents,
                "wildcard_token": self.wildcard_token,
                "facet_match_boost": self.facet_match_boost,
            },
            "auto_extraction": {
                "detect_language_from_content": self.detect_language,
                "extract_facets_from_folder_path": self.extract_from_path,
                "extract_facets_from_document_headers": self.extract_from_headers,
                "auto_detect_skills_from_content": self.auto_detect_skills,
            },
            "facets": [
                {
                    "key": f.key,
                    "label": f.label,
                    "type": f.type,
                    "default": f.default,
                    "normalize": f.normalize,
                    "wildcard_enabled": f.wildcard_enabled,
                    "allowed_values": list(f.allowed_values),
                    "path_segment_index": f.path_segment_index,
                    "indexed": f.indexed,
                }
                for f in self.facets
            ],
        }


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge dicts; lists and scalars from ``override`` replace ``base``."""
    out = copy.deepcopy(dict(base))
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _normalize_skill_token(raw: str) -> str:
    return re.sub(r"\s+", "-", str(raw).strip().lower())


def _build_tenant_config(tenant_id: str, merged: Mapping[str, Any]) -> TenantConfig:
    from app.core.config import get_settings

    raw_name = merged.get("tenant_name") or merged.get("name") or tenant_id
    raw_skills = merged.get("skills") or list(DEFAULT_SKILLS)
    raw_types = merged.get("allowed_types") or list(DEFAULT_ALLOWED_TYPES)
    skills = tuple(dict.fromkeys(_normalize_skill_token(s) for s in raw_skills if str(s).strip()))
    allowed = tuple(dict.fromkeys(normalize_extension(t) for t in raw_types if normalize_extension(t)))
    try:
        vec_coll = get_settings().vector_collection_for_tenant(tenant_id)
    except Exception:
        vec_coll = f"rag_chunks_{tenant_id}"
    return TenantConfig(
        tenant_id=tenant_id,
        tenant_name=str(raw_name),
        description=str(merged.get("description", "")),
        skills=skills,
        allowed_types=allowed,
        vector_db_collection=str(merged.get("vector_db_collection") or vec_coll),
    )


def _build_config(
    application_id: str,
    merged: Mapping[str, Any],
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
    tenant_cfg: TenantConfig | None = None,
) -> ApplicationConfig:
    chunking, retrieval, auto = merged["chunking"], merged["retrieval"], merged["auto_extraction"]
    facets = tuple(
        FacetSpec(
            key=str(f["key"]),
            label=str(f.get("label", f["key"])),
            type=str(f.get("type", "keyword")),
            default=f.get("default", WILDCARD),
            normalize=str(f.get("normalize", "lowercase")),
            wildcard_enabled=bool(f.get("wildcard_enabled", True)),
            allowed_values=tuple(str(v).lower() for v in f.get("allowed_values", ())),
            path_segment_index=f.get("path_segment_index"),
            indexed=bool(f.get("indexed", True)),
        )
        for f in merged.get("facets", [])
    )
    raw_skills = merged.get("skills") or (tenant_cfg.skills if tenant_cfg else DEFAULT_SKILLS)
    raw_types = merged.get("allowed_types") or (tenant_cfg.allowed_types if tenant_cfg else DEFAULT_ALLOWED_TYPES)
    skills = tuple(dict.fromkeys(_normalize_skill_token(s) for s in raw_skills if str(s).strip()))
    allowed_types = tuple(dict.fromkeys(normalize_extension(t) for t in raw_types if normalize_extension(t)))
    tenant_name = str(
        merged.get("tenant_name")
        or (tenant_cfg.tenant_name if tenant_cfg else None)
        or tenant_id
    )
    return ApplicationConfig(
        application_id=application_id,
        name=str(merged.get("name", application_id)),
        description=str(merged.get("description", "")),
        chunk_size=int(chunking["chunk_size"]),
        chunk_overlap=int(chunking["chunk_overlap"]),
        prepend_taxonomy_header=bool(chunking.get("prepend_taxonomy_header_for_embedding", False)),
        top_k=int(retrieval["top_k"]),
        min_score=float(retrieval["min_score"]),
        expand_linked_documents=bool(retrieval["expand_linked_documents"]),
        two_stage_soft_fallback=bool(retrieval["two_stage_soft_fallback"]),
        include_wildcard_documents=bool(retrieval["include_wildcard_documents"]),
        wildcard_token=str(retrieval.get("wildcard_token", WILDCARD)),
        facet_match_boost=float(retrieval["facet_match_boost"]),
        detect_language=bool(auto.get("detect_language_from_content", True)),
        extract_from_path=bool(auto.get("extract_facets_from_folder_path", True)),
        extract_from_headers=bool(auto.get("extract_facets_from_document_headers", True)),
        facets=facets,
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        skills=skills,
        allowed_types=allowed_types,
        auto_detect_skills=bool(auto.get("auto_detect_skills_from_content", True)),
        structured_strategy=str(chunking.get("structured_strategy", "headings_sections_subsections")),
        unstructured_strategy=str(chunking.get("unstructured_strategy", "recursive_overlap")),
    )


def validate_override(override: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an admin-supplied tenant or application config override."""
    unknown = set(override) - _ALLOWED_OVERRIDE_KEYS
    if unknown:
        raise BadRequestError(
            f"Unknown config keys: {sorted(unknown)}",
            public_message=f"Unknown config keys: {sorted(unknown)}",
        )
    clean = copy.deepcopy(dict(override))
    chunking = clean.get("chunking") or {}
    if "chunk_size" in chunking and int(chunking["chunk_size"]) < 100:
        raise BadRequestError("chunk_size too small", public_message="chunk_size must be >= 100")
    if "chunk_overlap" in chunking and int(chunking["chunk_overlap"]) < 0:
        raise BadRequestError("negative overlap", public_message="chunk_overlap must be >= 0")
    if "allowed_types" in clean:
        types_val = clean["allowed_types"]
        if not isinstance(types_val, list) or not types_val:
            raise BadRequestError(
                "invalid allowed_types",
                public_message="allowed_types must be a non-empty list of file extensions (e.g. ['.pdf', '.docx'])",
            )
        clean["allowed_types"] = [normalize_extension(t) for t in types_val if normalize_extension(t)]
    if "skills" in clean:
        skills_val = clean["skills"]
        if not isinstance(skills_val, list):
            raise BadRequestError("invalid skills", public_message="skills must be a list of strings")
        clean["skills"] = [_normalize_skill_token(s) for s in skills_val if str(s).strip()]
    if "facets" in clean:
        facets = clean["facets"]
        if not isinstance(facets, list) or not all(isinstance(f, dict) and f.get("key") for f in facets):
            raise BadRequestError("bad facets", public_message="facets must be a list of objects with a 'key'")
        keys = [f["key"] for f in facets]
        if len(set(keys)) != len(keys):
            raise BadRequestError("duplicate facets", public_message="facet keys must be unique")
        for f in facets:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", str(f["key"])):
                raise BadRequestError("bad facet key", public_message="facet keys must be snake_case")
    return clean


class ApplicationConfigRegistry:
    """Loads ``application_taxonomy_config.json`` and merges tenant + application overrides."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
        state_store: Any | None = None,
    ) -> None:
        self._lock = RLock()
        self._state_store = state_store
        self._defaults = copy.deepcopy(BUILTIN_DEFAULTS)
        if chunk_size is not None:
            self._defaults["chunking"]["chunk_size"] = chunk_size
        if chunk_overlap is not None:
            self._defaults["chunking"]["chunk_overlap"] = chunk_overlap
        self._tenants: dict[str, dict[str, Any]] = {}
        self._apps: dict[str, dict[str, Any]] = {}
        self._overrides: dict[tuple[str, str], dict[str, Any]] = {}
        if config_path and Path(config_path).is_file():
            try:
                data = json.loads(Path(config_path).read_text(encoding="utf-8"))
                self._defaults = deep_merge(self._defaults, data.get("defaults", {}))
                self._tenants = dict(data.get("tenants", {}))
                self._apps = dict(data.get("applications", {}))
            except (OSError, ValueError):
                logger.exception("Failed to load application config %s; using built-in defaults", config_path)
        if state_store is not None and hasattr(state_store, "load_app_configs"):
            self._overrides = dict(state_store.load_app_configs())

    def get_tenant_config(self, tenant_id: str = DEFAULT_TENANT_ID) -> TenantConfig:
        """Resolve tenant configuration (``tenant_id``, ``tenant_name``, ``skills``, ``allowed_types``)."""
        with self._lock:
            base: dict[str, Any] = {
                "tenant_name": self._defaults.get("tenant_name", tenant_id),
                "description": "",
                "skills": self._defaults.get("skills", list(DEFAULT_SKILLS)),
                "allowed_types": self._defaults.get("allowed_types", list(DEFAULT_ALLOWED_TYPES)),
            }
            if tenant_id in self._tenants:
                base = deep_merge(base, self._tenants[tenant_id])
            else:
                base["tenant_name"] = tenant_id if tenant_id != DEFAULT_TENANT_ID else base["tenant_name"]
            tenant_override = self._overrides.get((tenant_id, TENANT_SCOPE_APP_ID), {})
            merged = deep_merge(base, tenant_override)
            return _build_tenant_config(tenant_id, merged)

    def list_tenants(self) -> list[TenantConfig]:
        """List all configured tenants (from JSON + runtime overrides), preserving JSON declaration order."""
        with self._lock:
            ordered_ids: list[str] = list(self._tenants.keys())
            for t_id, _ in self._overrides.keys():
                if t_id not in ordered_ids:
                    ordered_ids.append(t_id)
            if DEFAULT_TENANT_ID not in ordered_ids:
                ordered_ids.append(DEFAULT_TENANT_ID)
        return [self.get_tenant_config(tid) for tid in ordered_ids]

    def set_tenant_override(
        self,
        tenant_id: str,
        override: Mapping[str, Any],
    ) -> TenantConfig:
        """Create or update tenant-level ``tenant_name``, ``skills``, ``allowed_types``, or defaults."""
        clean = validate_override(override)
        with self._lock:
            key = (tenant_id, TENANT_SCOPE_APP_ID)
            merged_override = deep_merge(self._overrides.get(key, {}), clean)
            self._overrides[key] = merged_override
        if self._state_store is not None and hasattr(self._state_store, "save_app_config"):
            self._state_store.save_app_config(tenant_id, TENANT_SCOPE_APP_ID, merged_override)
        return self.get_tenant_config(tenant_id)

    def get(self, application_id: str, tenant_id: str = DEFAULT_TENANT_ID) -> ApplicationConfig:
        with self._lock:
            tenant_cfg = self.get_tenant_config(tenant_id)
            merged = copy.deepcopy(self._defaults)
            # Apply tenant-level JSON and runtime overrides
            if tenant_id in self._tenants:
                merged = deep_merge(merged, self._tenants[tenant_id])
            merged = deep_merge(merged, self._overrides.get((tenant_id, TENANT_SCOPE_APP_ID), {}))
            # Apply application-level JSON and runtime overrides (keeping tenant's name/skills/allowed_types when tenant defines them)
            app_json = copy.deepcopy(self._apps.get(application_id, {}))
            if tenant_id in self._tenants or (tenant_id, TENANT_SCOPE_APP_ID) in self._overrides:
                app_json.pop("skills", None)
                app_json.pop("allowed_types", None)
                app_json.pop("tenant_name", None)
                merged = deep_merge(merged, app_json)
            else:
                merged = deep_merge(merged, app_json)
            merged = deep_merge(merged, self._overrides.get((tenant_id, application_id), {}))
            return _build_config(application_id, merged, tenant_id=tenant_id, tenant_cfg=tenant_cfg)

    def set_override(
        self, application_id: str, override: Mapping[str, Any], tenant_id: str = DEFAULT_TENANT_ID
    ) -> ApplicationConfig:
        clean = validate_override(override)
        with self._lock:
            key = (tenant_id, application_id)
            merged_override = deep_merge(self._overrides.get(key, {}), clean)
            tenant_cfg = self.get_tenant_config(tenant_id)
            candidate = deep_merge(
                deep_merge(
                    deep_merge(self._defaults, self._tenants.get(tenant_id, {})),
                    self._apps.get(application_id, {}),
                ),
                merged_override,
            )
            cfg = _build_config(application_id, candidate, tenant_id=tenant_id, tenant_cfg=tenant_cfg)
            if cfg.chunk_overlap >= cfg.chunk_size:
                raise BadRequestError(
                    "overlap >= size", public_message="chunk_overlap must be smaller than chunk_size"
                )
            self._overrides[key] = merged_override
        if self._state_store is not None and hasattr(self._state_store, "save_app_config"):
            self._state_store.save_app_config(tenant_id, application_id, merged_override)
        return cfg


# --------------------------------------------------------------------------- facet extraction
_SCRIPT_RANGES = (
    ("hi", (0x0900, 0x097F)),
    ("ja", (0x3040, 0x30FF)),
    ("zh", (0x4E00, 0x9FFF)),
)
_STOPWORDS = {
    "en": {"the", "and", "of", "to", "in", "is", "for", "that", "with", "this", "are"},
    "es": {"el", "la", "de", "que", "y", "en", "los", "para", "con", "por", "una"},
    "de": {"der", "die", "und", "das", "ist", "nicht", "mit", "für", "von", "zu", "den"},
    "fr": {"le", "la", "les", "des", "et", "est", "pour", "dans", "que", "une", "du"},
    "pt": {"o", "a", "de", "que", "e", "do", "da", "em", "para", "com", "não"},
}


def detect_language(text: str) -> str | None:
    """Cheap, dependency-free language guess (script ranges then stopword voting)."""
    sample = text[:4000]
    letters = [c for c in sample if c.isalpha()]
    if not letters:
        return None
    for lang, (lo, hi) in _SCRIPT_RANGES:
        if sum(1 for c in letters if lo <= ord(c) <= hi) / len(letters) > 0.2:
            return lang
    tokens = re.findall(r"[^\W\d_]+", sample.lower())
    scores = {lang: sum(1 for t in tokens if t in words) for lang, words in _STOPWORDS.items()}
    best, score = max(scores.items(), key=lambda kv: kv[1])
    return best if score >= 3 else None


def detect_skills_from_text(text: str, configured_skills: tuple[str, ...]) -> list[str]:
    """Match configured tenant/application skills mentioned in the document text."""
    if not text or not configured_skills:
        return []
    sample = text[:12000].lower()
    matched: list[str] = []
    for skill in configured_skills:
        norm = _normalize_skill_token(skill)
        if not norm or norm == "general":
            continue
        # Match either hyphenated ("hydraulic-repair") or space-separated ("hydraulic repair")
        phrase = norm.replace("-", r"[\s\-_]+")
        if re.search(rf"\b{phrase}\b", sample):
            matched.append(norm)
    return sorted(set(matched))


def normalize_value(spec: FacetSpec, value: Any) -> str:
    text = str(value).strip()
    if spec.normalize == "lowercase":
        text = text.lower()
    return re.sub(r"\s+", "-", text)


def _as_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if str(v).strip()]
    return [p for p in re.split(r"[,;|]", str(value)) if p.strip()]


def _coerce(spec: FacetSpec, value: Any) -> Any:
    if spec.is_list:
        return sorted({normalize_value(spec, v) for v in _as_list(value)})
    return normalize_value(spec, value)


def extract_taxonomy(
    config: ApplicationConfig,
    *,
    explicit: Mapping[str, Any] | None = None,
    relative_path: str = "",
    text: str = "",
) -> dict[str, Any]:
    """Resolve facet values. Priority: explicit > folder path > document header > detection > default."""
    result: dict[str, Any] = {}
    explicit = explicit or {}
    segments = [s for s in relative_path.replace("\\", "/").split("/") if s][:-1]  # drop filename
    kv_segments = {}
    for seg in segments:
        if "=" in seg:
            k, v = seg.split("=", 1)
            kv_segments[k.strip().lower()] = v.strip()
    header_text = text[:2500]
    for spec in config.facets:
        value: Any = None
        if spec.key in explicit and explicit[spec.key] not in (None, "", []):
            value = explicit[spec.key]
        elif config.extract_from_path and spec.key in kv_segments:
            value = kv_segments[spec.key]
        elif (
            config.extract_from_path
            and spec.path_segment_index is not None
            and not kv_segments
            and spec.path_segment_index < len(segments)
        ):
            value = segments[spec.path_segment_index]
        if value is None and config.extract_from_headers:
            pattern = re.compile(
                rf"^\s*(?:{re.escape(spec.key)}|{re.escape(spec.label)})\s*[:=]\s*(.+?)\s*$",
                re.IGNORECASE | re.MULTILINE,
            )
            m = pattern.search(header_text)
            if m:
                value = m.group(1)
        if value is None and spec.key == "language" and config.detect_language:
            value = detect_language(text)
        if (
            value in (None, "", [])
            and spec.key in {"technical_skills", "skills"}
            and config.auto_detect_skills
            and config.skills
        ):
            detected = detect_skills_from_text(text, config.skills)
            if detected:
                value = detected
        if value is None:
            value = spec.default
        coerced = _coerce(spec, value)
        if spec.allowed_values and not spec.is_list and coerced not in spec.allowed_values:
            coerced = _coerce(spec, spec.default)
        result[spec.key] = coerced
    return result


def normalize_taxonomy(config: ApplicationConfig, taxonomy: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise an admin-edited taxonomy; unknown facet keys are rejected."""
    out: dict[str, Any] = {}
    for key, value in taxonomy.items():
        spec = config.facet(key)
        if spec is None:
            raise BadRequestError(
                f"Unknown facet {key!r}", public_message=f"Unknown facet {key!r} for this application"
            )
        out[key] = _coerce(spec, value)
    return out


def build_facet_filters(
    config: ApplicationConfig, requested: Mapping[str, Any] | None
) -> dict[str, list[str]]:
    """Convert requested facet values into allowed-value lists (adds wildcard for scalar facets)."""
    filters: dict[str, list[str]] = {}
    for key, raw in (requested or {}).items():
        spec = config.facet(key)
        if spec is None or raw in (None, "", []):
            continue
        values = [normalize_value(spec, v) for v in _as_list(raw)]
        if (
            spec.wildcard_enabled
            and not spec.is_list
            and config.include_wildcard_documents
            and config.wildcard_token not in values
        ):
            values.append(config.wildcard_token)
        filters[key] = values
    return filters


def taxonomy_header(taxonomy: Mapping[str, Any]) -> str:
    """Compact contextual header (only non-wildcard facets) for optional embedding enrichment."""
    parts = []
    for key, value in taxonomy.items():
        if isinstance(value, list):
            if value:
                parts.append(f"{key}: {', '.join(value)}")
        elif value and value != WILDCARD:
            parts.append(f"{key}: {value}")
    return f"[{' | '.join(parts)}]" if parts else ""
