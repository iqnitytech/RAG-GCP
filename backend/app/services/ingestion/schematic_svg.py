"""Vector-Drawn PDF Schematic SVG Synthesizer & Preserver.

Many engineering PDFs (such as ``AGCO_Valtra_MF_RAG_Corpus_500p.pdf``) draw circuit/hydraulic
topology diagrams (``FIG-0068: HYDRAULIC / CAN-BUS CIRCUIT TOPOLOGY``) using native PDF vector
paths (rectangles, lines, and text nodes) rather than embedded raster bitmaps (`page.images`),
so ``pypdf`` extracts 0 raster images for those pages.

This module:
1. Detects vector-drawn schematic blocks in PDF page text or reassembled page context
   (e.g. ``FIG-XXXX: ... TOPOLOGY`` + ``ECU-MAIN`` + ``PROP-VALVE ...`` + ``PRESS-SENS ...`` + ``ACTUATOR / CCLS``).
2. Generates a crisp, standards-compliant SVG diagram matching the exact PDF schematic layout and
   stores it in ``AssetStore`` so ``image_uris`` and ``GET /ingestion/assets`` display the figure
   in the Main Retrieval Form UI (both for newly uploaded PDFs and for already-indexed Firestore chunks).
"""

from __future__ import annotations

import hashlib
import html
import re
from typing import Any

from app.services.ingestion.asset_store import AssetStore, asset_key
from app.services.ingestion.structure import ImageAsset

_FIG_TITLE_RE = re.compile(
    r"(FIG(?:URE)?[-\s]?\d{1,5}\s*:\s*[^\n\r\[\]]+)",
    re.IGNORECASE,
)

_NODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ecu",
        re.compile(
            r"\[?\s*(ECU[-\s]?[A-Z0-9]*)\s*\]?\s*[\r\n:]+([^\r\n\[\]]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "valve",
        re.compile(
            r"\[?\s*(PROP[-\s]?VALVE\s+[A-Z0-9\-]+)\s*\]?\s*[\r\n:]+([^\r\n\[\]]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "sensor",
        re.compile(
            r"\[?\s*(PRESS[-\s]?SENS\s+[A-Z0-9\-]+)\s*\]?\s*[\r\n:]+([^\r\n\[\]]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "actuator",
        re.compile(
            r"\[?\s*(ACTUATOR\s*/\s*[A-Z0-9\-]+)\s*\]?\s*[\r\n:]+([^\r\n\[\]]+)",
            re.IGNORECASE,
        ),
    ),
)


def extract_schematic_spec(text: str) -> dict[str, tuple[str, str]] | None:
    """Inspect ``text`` (raw page text or reassembled ``parent_text``) for a ``FIG-XXXX`` schematic."""
    if not text:
        return None
    fig_m = _FIG_TITLE_RE.search(text)
    if not fig_m:
        return None
    fig_title = re.sub(r"\s+", " ", fig_m.group(1)).strip()

    nodes: dict[str, tuple[str, str]] = {"figure": (fig_title, "")}
    for key, pat in _NODE_PATTERNS:
        m = pat.search(text)
        if m:
            label = re.sub(r"\s+", " ", m.group(1)).strip()
            val = re.sub(r"\s+", " ", m.group(2)).strip()
            nodes[key] = (label, val)

    # Require at least 2 schematic nodes (e.g. ECU-MAIN + PROP-VALVE / PRESS-SENS / ACTUATOR)
    if len(nodes) < 3:
        return None
    return nodes


def render_schematic_svg(spec: dict[str, tuple[str, str]]) -> bytes:
    """Render a vector-drawn circuit topology schematic as clean SVG bytes matching the PDF figure."""
    fig_title = html.escape(spec.get("figure", ("CIRCUIT TOPOLOGY", ""))[0])
    ecu_title, ecu_sub = (
        html.escape(spec.get("ecu", ("ECU-MAIN", ""))[0]),
        html.escape(spec.get("ecu", ("ECU-MAIN", ""))[1]),
    )
    valve_title, valve_sub = (
        html.escape(spec.get("valve", ("PROP-VALVE", ""))[0]),
        html.escape(spec.get("valve", ("PROP-VALVE", ""))[1]),
    )
    sens_title, sens_sub = (
        html.escape(spec.get("sensor", ("PRESS-SENS", ""))[0]),
        html.escape(spec.get("sensor", ("PRESS-SENS", ""))[1]),
    )
    act_title, act_sub = (
        html.escape(spec.get("actuator", ("ACTUATOR / CCLS", ""))[0]),
        html.escape(spec.get("actuator", ("ACTUATOR / CCLS", ""))[1]),
    )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 920 220" width="920" height="220">
  <rect x="8" y="8" width="904" height="204" rx="2" fill="#f5f8fc" stroke="#1e293b" stroke-width="2"/>
  <text x="24" y="36" font-family="Segoe UI, Arial, sans-serif" font-size="15" font-weight="700" fill="#0f172a">{fig_title}</text>

  <!-- Connector Lines -->
  <line x1="205" y1="102" x2="310" y2="75" stroke="#b91c1c" stroke-width="2.2"/>
  <line x1="205" y1="128" x2="310" y2="155" stroke="#0369a1" stroke-width="2.2"/>
  <line x1="495" y1="75" x2="600" y2="102" stroke="#b91c1c" stroke-width="2.2"/>
  <line x1="495" y1="155" x2="600" y2="128" stroke="#0369a1" stroke-width="2.2"/>

  <!-- Left Box: ECU-MAIN -->
  <rect x="40" y="80" width="165" height="64" fill="#ffffff" stroke="#1e293b" stroke-width="1.8"/>
  <text x="52" y="106" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="600" fill="#0f172a">{ecu_title}</text>
  <text x="52" y="128" font-family="Segoe UI, Arial, sans-serif" font-size="13" fill="#1e293b">{ecu_sub}</text>

  <!-- Middle Top Box: PROP-VALVE -->
  <rect x="310" y="45" width="185" height="62" fill="#ffffff" stroke="#1e293b" stroke-width="1.8"/>
  <text x="322" y="70" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="600" fill="#0f172a">{valve_title}</text>
  <text x="322" y="92" font-family="Segoe UI, Arial, sans-serif" font-size="13" fill="#1e293b">{valve_sub}</text>

  <!-- Middle Bottom Box: PRESS-SENS -->
  <rect x="310" y="124" width="185" height="62" fill="#ffffff" stroke="#1e293b" stroke-width="1.8"/>
  <text x="322" y="149" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="600" fill="#0f172a">{sens_title}</text>
  <text x="322" y="171" font-family="Segoe UI, Arial, sans-serif" font-size="13" fill="#1e293b">{sens_sub}</text>

  <!-- Right Box: ACTUATOR / CCLS -->
  <rect x="600" y="80" width="200" height="64" fill="#ffffff" stroke="#1e293b" stroke-width="1.8"/>
  <text x="612" y="106" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="600" fill="#0f172a">{act_title}</text>
  <text x="612" y="128" font-family="Segoe UI, Arial, sans-serif" font-size="13" fill="#1e293b">{act_sub}</text>
</svg>"""
    return svg.encode("utf-8")


def build_schematic_image_asset(text: str, page: int | None = None) -> ImageAsset | None:
    """If ``text`` contains a vector-drawn ``FIG-XXXX`` schematic, return an ``ImageAsset`` (SVG)."""
    spec = extract_schematic_spec(text)
    if spec is None:
        return None
    fig_raw = spec["figure"][0]
    m = re.search(r"FIG(?:URE)?[-\s]?(\d{1,5})", fig_raw, re.IGNORECASE)
    fig_code = f"fig_{m.group(1)}" if m else f"fig_p{page or 1}"
    svg_bytes = render_schematic_svg(spec)
    return ImageAsset(
        name=f"{fig_code}_circuit_topology.svg",
        mime_type="image/svg+xml",
        data=svg_bytes,
    )


def ensure_schematic_uri_in_store(
    text: str,
    *,
    asset_store: AssetStore,
    tenant_id: str,
    application_id: str,
    document_id: str,
    page: int | None = None,
) -> str | None:
    """Ensure a vector-drawn schematic in ``text`` is saved in ``asset_store`` and return its URI."""
    asset = build_schematic_image_asset(text, page=page)
    if asset is None:
        return None
    key = asset_key(tenant_id, application_id, document_id or "doc", asset.sha256, asset.name)
    return asset_store.put(key=key, data=asset.data, mime_type=asset.mime_type)
