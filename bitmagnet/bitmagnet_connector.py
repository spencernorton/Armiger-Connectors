#!/usr/bin/env python3
"""Armiger classification, GraphQL sync and Torznab filtering for stock Bitmagnet."""
from __future__ import annotations

from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

TORZNAB_NS = "http://torznab.com/schemas/2015/feed"
ET.register_namespace("torznab", TORZNAB_NS)

BITMAGNET_CONTENT_TYPE_MAP: Dict[str, Optional[str]] = {
    "movie": "movie",
    "tv_show": "tv_show",
    "music": "music",
    "ebook": "ebook",
    "audiobook": "audiobook",
    "comic": "comic",
    "software": "software",
    "game": "game",
    "course": "ebook",
    "xxx": "xxx",
    "unknown": None,
}

BITMAGNET_TORZNAB_CATEGORY_MAP: Dict[str, Tuple[int, str]] = {
    "movie": (2000, "Movie"),
    "tv_show": (5000, "TV show"),
    "music": (3000, "Music"),
    "audiobook": (3030, "Audiobook"),
    "ebook": (7000, "E-book"),
    "course": (7000, "E-book"),
    "comic": (7030, "Comic"),
    "software": (4000, "Software"),
    "game": (4050, "Game"),
    "xxx": (6000, "XXX"),
}

ARMIGER_CATEGORY_TAG_TO_CONTENT_TYPE: Dict[str, str] = {
    "armiger-movie": "movie",
    "armiger-tv-show": "tv_show",
    "armiger-music": "music",
    "armiger-ebook": "ebook",
    "armiger-audiobook": "audiobook",
    "armiger-comic": "comic",
    "armiger-software": "software",
    "armiger-game": "game",
    "armiger-course": "ebook",
    "armiger-xxx": "xxx",
}

_DISGUISED_EXEC_RE = re.compile(
    r"\.(?:mkv|mp4|avi|mov|wmv|flv|webm|mp3|flac|m4b|epub|pdf|cbz|cbr|srt|ass)"
    r"\.(?:exe|scr|bat|cmd|ps1|vbs|js|hta|msi|com|pif|lnk)$",
    re.IGNORECASE,
)
_STANDALONE_LURE_RE = re.compile(r"\.(?:scr|hta|pif|vbs|lnk)$", re.IGNORECASE)
_NON_KEBAB_RE = re.compile(r"[^a-z0-9]+")

GRAPHQL_RECENT_TORRENTS_QUERY = """
query ArmigerRecentTorrents($input: TorrentContentSearchQueryInput!) {
  torrentContent {
    search(input: $input) {
      hasNextPage
      items {
        infoHash
        contentType
        title
        seeders
        leechers
        torrent {
          infoHash
          name
          size
          filesCount
          hasFilesInfo
          seeders
          leechers
          tagNames
        }
      }
    }
  }
}
""".strip()

GRAPHQL_RESOLVE_CONTENT_QUERY = """
query ArmigerResolveContent($input: TorrentContentSearchQueryInput!) {
  torrentContent {
    search(input: $input) {
      items {
        infoHash
        contentType
        contentSource
        contentId
        content {
          title
          originalTitle
          releaseYear
          attributes {
            source
            key
            value
          }
        }
      }
    }
  }
}
""".strip()

GRAPHQL_TORRENT_FILES_QUERY = """
query ArmigerTorrentFiles($input: TorrentFilesQueryInput!) {
  torrent {
    files(input: $input) {
      items {
        infoHash
        path
        size
      }
    }
  }
}
""".strip()

GRAPHQL_DELETE_MUTATION = """
mutation TorrentDelete($infoHashes: [Hash20!]!) {
  torrent {
    delete(infoHashes: $infoHashes)
  }
}
""".strip()

GRAPHQL_PUT_TAGS_MUTATION = """
mutation TorrentPutTags($infoHashes: [Hash20!]!, $tagNames: [String!]!) {
  torrent {
    putTags(infoHashes: $infoHashes, tagNames: $tagNames)
  }
}
""".strip()

GRAPHQL_DELETE_TAGS_MUTATION = """
mutation TorrentDeleteTags($infoHashes: [Hash20!], $tagNames: [String!]) {
  torrent {
    deleteTags(infoHashes: $infoHashes, tagNames: $tagNames)
  }
}
""".strip()

BITMAGNET_VIABILITY_TAG_MAP: Dict[str, str] = {
    "alive_viable": "armiger-viability-alive-viable",
    "degraded_viable": "armiger-viability-degraded",
    "suspect_stalled": "armiger-viability-stalled",
    "dead_known_zero": "armiger-viability-dead",
    "dead": "armiger-viability-dead",
    "unknown_cold": "armiger-viability-unknown-cold",
}

# Viability tiers that mean the swarm cannot complete a download. Current models
# emit "dead_known_zero"; "dead" is kept for older model bundles.
DEAD_VIABILITY_TIERS = frozenset({"dead", "dead_known_zero"})

LEGACY_VIABILITY_TAG_REPAIR_MAP: Dict[str, str] = {
    "armiger-viability-dea-c24281f7": "armiger-viability-dead",
    "armiger-viability-deg-7c170f8b": "armiger-viability-degraded",
    "armiger-viability-sus-cdc9d2c6": "armiger-viability-stalled",
}

BITMAGNET_TAG_ALIAS_MAP: Dict[str, str] = {
    "armiger-viability-degraded-viable": "armiger-viability-degraded",
    "armiger-viability-suspect-stalled": "armiger-viability-stalled",
    "armiger-viability-dead-known-zero": "armiger-viability-dead",
    **LEGACY_VIABILITY_TAG_REPAIR_MAP,
}


def sanitize_bitmagnet_tag(tag: str) -> str:
    """Normalize to stock Bitmagnet's kebab-case and 30-character limit."""
    normalized = _NON_KEBAB_RE.sub("-", str(tag or "").strip().lower()).strip("-")
    normalized = BITMAGNET_TAG_ALIAS_MAP.get(normalized, normalized)
    if len(normalized) > 30:
        suffix = hashlib.sha256(normalized.encode()).hexdigest()[:8]
        normalized = normalized[:21].rstrip("-") + "-" + suffix
    return normalized


def _has_armiger_artifacts(mpath: Path) -> bool:
    has_ultra = (mpath / "armiger_ultra_pipeline.py").exists() and (
        (mpath / "armiger_ultra.fp32.onnx").exists() or (mpath / "armiger.int8.onnx").exists()
    )
    has_base = (mpath / "armiger_inference.py").exists() and (
        (mpath / "armiger.onnx").exists() or (mpath / "armiger.int8.onnx").exists()
    )
    return has_ultra or has_base


def ensure_armiger_model_dir(
    model_dir: str | Path,
    *,
    hf_repo: str = "NorviTech/armiger-ultra",
    auto_download: bool = False,
) -> Path:
    """Resolve `model_dir` across local/sibling/cache paths and optionally bootstrap from Hugging Face."""
    requested = Path(model_dir).expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[1]
    candidates = [
        requested,
        Path.cwd().resolve(),
        (repo_root.parent / "armiger").resolve(),
        (Path.home() / ".cache" / "armiger-ultra").resolve(),
    ]
    for cand in candidates:
        if _has_armiger_artifacts(cand):
            return cand

    if auto_download:
        target = requested
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            target = (Path.home() / ".cache" / "armiger-ultra").resolve()
            target.mkdir(parents=True, exist_ok=True)
        from huggingface_hub import snapshot_download
        snapshot_download(repo_id=hf_repo, local_dir=str(target))
        return target
    return requested


def load_armiger_classifier(
    model_dir: str | Path,
    variant: str = "ultra",
    *,
    preload_catalog: Optional[bool] = None,
    auto_download: bool = False,
    hf_repo: Optional[str] = None,
    opt_in_sharing: Optional[bool] = None,
) -> Any:
    """Load `ArmigerUltraPipeline` if present in `model_dir`, else `ArmigerONNXClassifier`."""
    # Installed Armiger owns code and verified data downloads. Never import code
    # from the model cache in this path; legacy HF bundles remain supported below.
    try:
        from armiger.artifacts import download_model
    except ImportError:
        download_model = None
    if download_model is not None:
        if hf_repo not in (None, "NorviTech/armiger-ultra"):
            raise ValueError("Use a local verified model directory with installed Armiger")
        from armiger import ArmigerUltraPipeline
        preset = "all" if variant in ("cpu", "int8", "armiger") else "ultra"
        mpath = download_model(model_dir, variant=preset, offline=not auto_download)
        if preload_catalog is None:
            preload_catalog = os.environ.get("ARMIGER_USE_ZERO_CUE_CATALOG", "true").lower() == "true"
        return ArmigerUltraPipeline.from_directory(
            mpath, variant=variant, preload_catalog=preload_catalog,
            rsi_mode=os.environ.get("ARMIGER_DHT_RSI_MODE") or None,
            opt_in_sharing=opt_in_sharing,
            offline=not auto_download,
        )
    eff_repo = hf_repo or os.environ.get("ARMIGER_HF_REPO", "NorviTech/armiger-ultra")
    mpath = ensure_armiger_model_dir(model_dir, hf_repo=eff_repo, auto_download=auto_download)
    if str(mpath) in sys.path:
        sys.path.remove(str(mpath))
    sys.path.insert(0, str(mpath))
    if preload_catalog is None:
        preload_catalog = os.environ.get("ARMIGER_USE_ZERO_CUE_CATALOG", "true").lower() == "true"
    if (mpath / "armiger_ultra_pipeline.py").exists():
        from armiger_ultra_pipeline import ArmigerUltraPipeline
        return ArmigerUltraPipeline.from_directory(
            mpath,
            variant=variant,
            preload_catalog=preload_catalog,
            rsi_mode=os.environ.get("ARMIGER_DHT_RSI_MODE") or None,
            opt_in_sharing=opt_in_sharing,
            offline=not auto_download,
        )
    from armiger_inference import ArmigerONNXClassifier
    onnx_name = "armiger.onnx" if (mpath / "armiger.onnx").exists() else "armiger.int8.onnx"
    return ArmigerONNXClassifier(
        onnx_path=str(mpath / onnx_name),
        vocab_path=str(mpath / "vocab.json"),
        calibration_path=str(mpath / "calibration.json"),
    )


def has_disguised_executable(name: str, files: Sequence[Mapping[str, Any]], category: str) -> bool:
    """Deterministic safety check for double-extension lures (`.mkv.exe`, `.scr`, `.lnk`)."""
    candidates = [name] + [str(f.get("path") or f.get("name") or "") for f in files]
    for path in candidates:
        clean = path.strip()
        if not clean:
            continue
        if _DISGUISED_EXEC_RE.search(clean):
            return True
        if category not in {"software", "game"} and _STANDALONE_LURE_RE.search(clean):
            return True
    return False


def _head_label(heads: Any, key: str, default: str) -> str:
    if not isinstance(heads, Mapping):
        return default
    val = heads.get(key)
    if isinstance(val, Mapping):
        return str(val.get("label") or default)
    if isinstance(val, str) and val:
        return val
    return default


def normalize_prediction(pred: Any, row: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize either an `ArmigerUltraPrediction` object or an `ArmigerONNXClassifier` dict."""
    get = pred.get if isinstance(pred, Mapping) else lambda key, default=None: getattr(pred, key, default)
    heads = get("heads", {})
    category = str(get("category") or _head_label(heads, "category", "unknown"))
    adult = str(get("adult") or _head_label(heads, "adult", "non_adult"))
    junk = str(get("junk") or _head_label(heads, "junk", "clean"))
    anime = str(get("anime") or _head_label(heads, "anime", "non_anime"))
    lang = str(get("lang") or _head_label(heads, "lang", "multi_or_unknown"))
    eng_subs = str(get("english_subs") or _head_label(heads, "english_subs", "unknown"))
    title_lang = str(get("title_language") or _head_label(heads, "title_language", "english_title"))
    owner_scope = str(get("owner_scope") or _head_label(heads, "owner_scope", "allowed_type"))
    gates = get("mondrian_gates", {})
    csam_safe = bool(get("csam_safety", {}).get("is_safe", True))
    honeypot = bool(get("honeypot_trap", {}).get("is_honeypot_trap", False))
    sw_obj = get("swarm_viability")
    sw_obj = sw_obj if isinstance(sw_obj, Mapping) else {}
    viability_tier = str(sw_obj.get("viability_tier", "unknown"))
    viability_prob = float(sw_obj.get("viability_prob", 0.5))
    survival_net_prob = float(sw_obj.get("survival_net_prob", viability_prob))

    disguised_exec = has_disguised_executable(
        str(row.get("name") or ""),
        row.get("files") or [],
        category,
    )
    span_bio = heads.get("span_bio") if isinstance(heads, Mapping) and isinstance(heads.get("span_bio"), Mapping) else None
    return {
        "infohash": str(row.get("infohash") or "").lower(),
        "category": category,
        "adult": adult,
        "junk": "junk" if disguised_exec else junk,
        "anime": anime,
        "anime_dub_status": (
            heads.get("anime", {}).get("anime_dub_status")
            if isinstance(heads, Mapping) and isinstance(heads.get("anime"), Mapping)
            else None
        ),
        "lang": lang,
        "english_subs": eng_subs,
        "title_language": title_lang,
        "owner_scope": owner_scope,
        "span_bio": span_bio,
        "csam_safe": csam_safe,
        "disguised_executable": disguised_exec,
        "honeypot_trap": honeypot,
        "viability_tier": viability_tier,
        "viability_prob": viability_prob,
        "survival_net_prob": survival_net_prob,
        "mondrian_passed": bool(gates.get("passed_all", True)) and not disguised_exec,
    }


def extract_torznab_item_row(item_elem: ET.Element) -> Dict[str, Any]:
    title = (item_elem.findtext("title") or "").strip()
    size_text = item_elem.findtext("size") or "0"
    try:
        size_val = int(size_text)
    except ValueError:
        size_val = 0

    attrs: Dict[str, str] = {}
    for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr"):
        name = (attr.attrib.get("name") or "").lower().strip()
        val = attr.attrib.get("value") or ""
        if name:
            attrs[name] = val

    seeders = int(attrs.get("seeders", "0") or 0)
    peers = int(attrs.get("peers", "0") or 0)
    leechers = max(peers - seeders, int(attrs.get("leechers", "0") or 0))
    grabs = int(attrs["grabs"]) if "grabs" in attrs and attrs["grabs"].strip() else None
    infohash = attrs.get("infohash") or ""

    files_attr = attrs.get("files") or ""
    # Torznab defines `files` as a file count, which carries no paths.
    if files_attr and not files_attr.strip().isdigit():
        files = [{"path": p.strip(), "size": size_val} for p in files_attr.split(";") if p.strip()]
    else:
        tail = title.rsplit(".", 1)[-1].lower() if "." in title else ""
        known_exts = {
            "mkv", "mp4", "avi", "flac", "mp3", "m4b", "epub", "pdf",
            "cbz", "cbr", "iso", "exe", "scr", "vbs", "bat", "cmd", "lnk", "ps1", "msi",
        }
        if tail in known_exts:
            files = [{"path": title, "size": size_val}]
        else:
            low = title.lower()
            if any(k in low for k in ("flac", "24bit", "lossless")):
                synth_ext = ".flac"
            elif any(k in low for k in ("m4b", "audiobook", "unabridged")):
                synth_ext = ".m4b"
            elif any(k in low for k in ("epub", "ebook")):
                synth_ext = ".epub"
            elif any(k in low for k in ("cbz", "cbr")):
                synth_ext = ".cbz"
            else:
                synth_ext = ".mkv"
            files = [{"path": f"{title}{synth_ext}", "size": size_val}]

    return {
        "infohash": infohash,
        "name": title,
        "size": size_val,
        "files": files,
        "file_count": len(files),
        "swarm": {
            "tracker_known": bool(seeders > 0 or leechers > 0 or "seeders" in attrs),
            "tracker_seeders": seeders,
            "tracker_leechers": leechers,
            "tracker_completed": grabs,
        },
    }


def resolve_bitmagnet_torznab_category(
    pred: Any, *, isolate_adult_namespace: bool = True
) -> Optional[Tuple[int, str]]:
    """Map an Armiger prediction to stock Bitmagnet's Torznab `(category_id, category_label)`."""
    get = pred.get if isinstance(pred, Mapping) else lambda k, d=None: getattr(pred, k, d)
    heads = get("heads") if isinstance(get("heads"), Mapping) else {}
    category = str(get("category") or _head_label(heads, "category", "unknown")).strip().lower()
    adult = str(get("adult") or _head_label(heads, "adult", "non_adult")).strip().lower()
    if isolate_adult_namespace and adult == "adult" and category != "xxx":
        return BITMAGNET_TORZNAB_CATEGORY_MAP["xxx"]
    return BITMAGNET_TORZNAB_CATEGORY_MAP.get(category)


def is_unclassified_torznab_item(item_elem: ET.Element) -> bool:
    """Return True if a Torznab `<item>` has an `Unknown`/`Other` category or `8000` category attr."""
    cat_text = (item_elem.findtext("category") or "").strip().lower()
    cat_attrs = [
        (attr.attrib.get("value") or "").strip().lower()
        for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr")
        if (attr.attrib.get("name") or "").strip().lower() == "category"
    ]
    if cat_text in ("", "unknown", "other", "8000"):
        if not cat_attrs:
            return True
        if all(
            v in ("", "0", "unknown", "other") or (v.isdigit() and 8000 <= int(v) < 9000)
            for v in cat_attrs
        ):
            return True
    if any(
        v in ("unknown", "other") or (v.isdigit() and 8000 <= int(v) < 9000)
        for v in cat_attrs
    ):
        return True
    return False


def rewrite_torznab_item_category(
    item_elem: ET.Element,
    pred: Any,
    *,
    isolate_adult_namespace: bool = True,
) -> Optional[Tuple[int, str]]:
    """Upgrade `Unknown`/`Other` (`8000`) Torznab item categories to the Armiger-predicted category."""
    resolved = resolve_bitmagnet_torznab_category(pred, isolate_adult_namespace=isolate_adult_namespace)
    if resolved is None:
        return None
    cat_id, cat_label = resolved
    force_adult = isolate_adult_namespace and cat_id == 6000
    if not force_adult and not is_unclassified_torznab_item(item_elem):
        return resolved

    cat_elem = item_elem.find("category")
    if cat_elem is None:
        cat_elem = ET.SubElement(item_elem, "category")
        cat_elem.text = cat_label
    elif force_adult or (cat_elem.text or "").strip().lower() in ("", "unknown", "other", "8000"):
        cat_elem.text = cat_label

    cat_attrs = [
        attr
        for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr")
        if (attr.attrib.get("name") or "").strip().lower() == "category"
    ]
    if cat_attrs:
        for attr in cat_attrs:
            val = (attr.attrib.get("value") or "").strip().lower()
            if (
                force_adult
                or val in ("", "0", "unknown", "other")
                or (val.isdigit() and 8000 <= int(val) < 9000)
            ):
                attr.set("value", str(cat_id))
    else:
        ET.SubElement(item_elem, f"{{{TORZNAB_NS}}}attr", name="category", value=str(cat_id))
    return resolved


def parse_requested_torznab_categories(
    t_param: str, cat_values: Optional[Sequence[str]] = None
) -> Optional[set[int]]:
    """Return the set of Bitmagnet Torznab category IDs matching `t` and `cat`, or None if unfiltered."""
    t_clean = (t_param or "").strip().lower()
    type_cats: Optional[set[int]] = None
    if t_clean in ("movie", "movies"):
        type_cats = {2000}
    elif t_clean in ("tvsearch", "tv"):
        type_cats = {5000}
    elif t_clean == "music":
        type_cats = {3000}
    elif t_clean == "book":
        type_cats = {7000, 7030, 3030}

    raw_cats: List[int] = []
    for raw in cat_values or ():
        for part in str(raw or "").split(","):
            part_s = part.strip()
            if part_s.isdigit():
                raw_cats.append(int(part_s))

    explicit_cats: Optional[set[int]] = None
    if raw_cats:
        explicit_cats = set()
        for cid in raw_cats:
            if 2000 <= cid < 3000:
                explicit_cats.add(2000)
            elif cid == 3030:
                explicit_cats.add(3030)
            elif 3000 <= cid < 4000:
                explicit_cats.add(3000)
                if cid == 3000:
                    explicit_cats.add(3030)
            elif 4000 <= cid < 5000:
                explicit_cats.update((4000, 4050))
            elif 5000 <= cid < 6000:
                explicit_cats.add(5000)
            elif 6000 <= cid < 7000:
                explicit_cats.add(6000)
            elif cid == 7030:
                explicit_cats.add(7030)
            elif 7000 <= cid < 8000:
                explicit_cats.update((7000, 7030, 3030))
            elif 8000 <= cid < 9000:
                explicit_cats.add(8000)

    if type_cats is not None and explicit_cats is not None:
        intersected = type_cats & explicit_cats
        return intersected if intersected else (type_cats | explicit_cats)
    return explicit_cats if explicit_cats is not None else type_cats


def _torznab_item_dedup_key(item_elem: ET.Element) -> str:
    for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr"):
        if (attr.attrib.get("name") or "").strip().lower() == "infohash":
            ih = (attr.attrib.get("value") or "").strip().lower()
            if ih:
                return f"ih:{ih}"
    guid = (item_elem.findtext("guid") or "").strip().lower()
    if guid:
        return f"guid:{guid}"
    title = (item_elem.findtext("title") or "").strip().lower()
    return f"title:{title}"


_LEADING_ARTICLES = frozenset({"the", "a", "an", "le", "la", "les", "el", "il"})
_EXT_ID_TORZNAB_ATTRS = frozenset({"imdb", "imdbid", "tmdb", "tmdbid", "tvdb", "tvdbid"})
_SITE_NOISE_PREFIX_RE = re.compile(
    r"^\s*(?:\[\s*)?(?:www\.)?[a-z0-9][a-z0-9-]*\.(?:com|net|org|info|biz|me|tv|cc|to|io|xyz|club|se|eu|nz|link|app|us|uk|co)\b(?:\s*\])?[\s._]*-+[\s._]*",
    re.IGNORECASE,
)
_CJK_OR_GROUP_PREFIX_RE = re.compile(r"^\s*(?:【[^】]+】[\s._-]*|\[[^\]]+\][\s._]+)")
_RELEASE_CUT_RE = re.compile(
    r"(?i)(?:^|[\s._\-\[\(])(?:"
    r"s\d{1,4}(?:[\s._-]*e\d{1,4}|[\s._\-]*s\d{1,4}|$|[\s._\-\]\)])"
    r"|season[\s._-]*\d{1,4}\b"
    r"|\d{1,2}x\d{1,3}\b"
    r"|complete[\s._-]*(?:series|season)\b"
    r"|(?:2160|1440|1080|720|576|540|480|360)[pi]\b"
    r"|(?:web[\s._-]*dl|webrip|bluray|bdrip|brrip|dvdrip|hdtv|remux|uhd)\b"
    r"|(?:x264|x265|hevc|h[\s._]?264|h[\s._]?265|av1|xvid)\b"
    r")"
)
_TRAILING_YEAR_RE = re.compile(r"^(.*\S)[\s._\-\(\[]+((?:19|20)\d{2})[\)\]]*\s*$")
_EXPLICIT_EPISODE_RE = re.compile(r"(?i)(?:^|[\s._\-\[\(])(?:s\d+[\s._-]*e\d+|\d{1,2}x\d{1,3})(?!\d)")


def _torznab_item_infohash(item_elem: ET.Element) -> str:
    for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr"):
        if (attr.attrib.get("name") or "").strip().lower() == "infohash":
            ih = (attr.attrib.get("value") or "").strip().lower()
            if len(ih) == 40 and all(c in "0123456789abcdef" for c in ih):
                return ih
    guid = (item_elem.findtext("guid") or "").strip().lower()
    if len(guid) == 40 and all(c in "0123456789abcdef" for c in guid):
        return guid
    return ""


def _torznab_item_has_external_id(item_elem: ET.Element) -> bool:
    for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr"):
        name = (attr.attrib.get("name") or "").strip().lower()
        val = (attr.attrib.get("value") or "").strip()
        if name in _EXT_ID_TORZNAB_ATTRS and val and val not in ("0", "tt0"):
            return True
    return False


def _torznab_item_matches_allowed_categories(
    item_elem: ET.Element,
    allowed_category_ids: Optional[set[int]],
) -> bool:
    if allowed_category_ids is None:
        return True
    cat_vals = [
        (attr.attrib.get("value") or "").strip()
        for attr in item_elem.findall(f"{{{TORZNAB_NS}}}attr")
        if (attr.attrib.get("name") or "").strip().lower() == "category"
    ]
    parsed = parse_requested_torznab_categories("", [v for v in cat_vals if v.isdigit()])
    if parsed:
        return bool(parsed & allowed_category_ids)
    cat_text = (item_elem.findtext("category") or "").strip().lower()
    if "tv" in cat_text:
        return 5000 in allowed_category_ids
    if "movie" in cat_text:
        return 2000 in allowed_category_ids
    return False


def _strict_title_key(text: str) -> str:
    cleaned = str(text or "").replace("'", "").replace("’", "").replace("`", "")
    cleaned = cleaned.replace("&", " and ")
    tokens = re.findall(r"[a-z0-9]+", cleaned.lower())
    return " ".join(tokens)


def _family_title_key(text: str) -> str:
    tokens = _strict_title_key(text).split()
    if len(tokens) > 1 and tokens[0] in _LEADING_ARTICLES:
        tokens = tokens[1:]
    return " ".join(tokens)


def _extract_release_base_title_and_year(release_name: str) -> Tuple[str, Optional[int]]:
    s = str(release_name or "").strip()
    for _ in range(3):
        m_site = _SITE_NOISE_PREFIX_RE.match(s)
        if not m_site:
            break
        s = s[m_site.end():]
    m_grp = _CJK_OR_GROUP_PREFIX_RE.match(s)
    if m_grp and m_grp.end() < len(s):
        s = s[m_grp.end():]
    # Remove CJK prefix before dotted Latin title if present
    s = re.sub(r"^[\u3000-\u9fff\uff00-\uffef\[\]0-9\s._-]+(?=[A-Za-z])", "", s)
    cut = _RELEASE_CUT_RE.search(s)
    head = s[: cut.start()] if cut and cut.start() > 0 else s
    head = head.strip(" ._-[]()")
    year: Optional[int] = None
    ym = _TRAILING_YEAR_RE.match(head)
    if ym:
        candidate_base = ym.group(1).strip(" ._-[]()")
        if _strict_title_key(candidate_base):
            head = candidate_base
            year = int(ym.group(2))
    return head, year


def _release_matches_expected_titles(
    release_name: str,
    expected_titles: Sequence[str],
    *,
    expected_year: Optional[int] = None,
    is_tv: bool = False,
    season: Optional[str] = None,
) -> bool:
    base_title, parsed_year = _extract_release_base_title_and_year(release_name)
    cand_strict = _strict_title_key(base_title)
    if not cand_strict:
        return False
    cand_family = _family_title_key(base_title)

    strict_targets: set[str] = set()
    multi_word_family_targets: set[str] = set()
    for raw in expected_titles:
        st = _strict_title_key(raw)
        if st:
            strict_targets.add(st)
        fk = _family_title_key(raw)
        if fk and " " in fk:
            multi_word_family_targets.add(fk)

    if cand_strict not in strict_targets and cand_family not in multi_word_family_targets:
        return False

    if expected_year is not None and parsed_year is not None:
        diff = parsed_year - expected_year
        if is_tv:
            if diff < -1:
                return False
            s_clean = (season or "").strip()
            s_is_one = (s_clean.isdigit() and int(s_clean) == 1) or bool(
                re.search(r"(?i)(?:^|[\s._\-\[\(])(?:s0*1(?!\d)|season[\s._-]*0*1(?!\d)|0*1x\d+)", release_name)
                and not re.search(r"(?i)s0*1[\s._-]*s0*[2-9]", release_name)
            )
            if s_is_one and abs(diff) > 1:
                return False
        else:
            if abs(diff) > 1:
                return False
    return True


def _title_matches_season_ep(
    title: str, season: Optional[str] = None, ep: Optional[str] = None
) -> bool:
    s_str = (season or "").strip()
    e_str = (ep or "").strip()
    s_num = int(s_str) if s_str.isdigit() else None
    e_num = int(e_str) if e_str.isdigit() else None
    if s_num is None and e_num is None:
        return True
    if s_num is not None and e_num is not None:
        pat = rf"(?i)(?:^|[\s._\-\[\(])(?:s0*{s_num}(?:[\s._\-]*e\d+)*[\s._\-]*e0*{e_num}|0*{s_num}x0*{e_num})(?!\d)"
        if re.search(pat, title):
            return True
        # Whole-season pack for season `s_num` (no episode number marker) satisfies episode queries.
        season_pack_pat = rf"(?i)(?:^|[\s._\-\[\(])(?:s0*{s_num}(?:$|[\s._\-\]\)])|season[\s._\-]*0*{s_num}(?:$|[\s._\-\]\)]))"
        if re.search(season_pack_pat, title) and not _EXPLICIT_EPISODE_RE.search(title):
            return True
        return False
    if s_num is not None:
        pat = rf"(?i)(?:^|[\s._\-\[\(])(?:s0*{s_num}(?!\d)|season[\s._\-]*0*{s_num}(?!\d)|0*{s_num}x\d+)"
        return bool(re.search(pat, title))
    pat = rf"(?i)(?:^|[\s._\-\[\(])(?:e0*{e_num}|ep(?:isode)?[\s._\-]*0*{e_num}|-\s*0*{e_num})(?!\d)"
    return bool(re.search(pat, title))


def merge_unclassified_torznab_items(
    primary_xml: bytes,
    fallback_xml: bytes,
    *,
    season: Optional[str] = None,
    ep: Optional[str] = None,
    expected_titles: Optional[Sequence[str]] = None,
    expected_year: Optional[int] = None,
    is_tv: bool = False,
    allowed_category_ids: Optional[set[int]] = None,
    linked_hash_lookup: Optional[Callable[[Sequence[str]], set[str]]] = None,
) -> Tuple[bytes, set[str]]:
    """Append unlinked (`Unknown` / `8000`, or unlinked typed on ID searches) items from `fallback_xml`."""
    try:
        primary_root = ET.fromstring(primary_xml)
        fallback_root = ET.fromstring(fallback_xml)
    except ET.ParseError:
        return primary_xml, set()
    primary_channel = primary_root.find("channel")
    fallback_channel = fallback_root.find("channel")
    if primary_channel is None or fallback_channel is None:
        return primary_xml, set()

    existing_keys = {
        _torznab_item_dedup_key(it) for it in primary_channel.findall("item")
    }
    candidates: List[Tuple[str, ET.Element, bool, str]] = []
    typed_hashes: List[str] = []

    for item in fallback_channel.findall("item"):
        key = _torznab_item_dedup_key(item)
        if not key or key in existing_keys:
            continue
        is_uncl = is_unclassified_torznab_item(item)
        if expected_titles is None:
            if not is_uncl:
                continue
        else:
            if _torznab_item_has_external_id(item):
                continue
            if not is_uncl and not _torznab_item_matches_allowed_categories(item, allowed_category_ids):
                continue
        title = (item.findtext("title") or "").strip()
        if expected_titles is not None and not _release_matches_expected_titles(
            title,
            expected_titles,
            expected_year=expected_year,
            is_tv=is_tv,
            season=season,
        ):
            continue
        if not _title_matches_season_ep(title, season=season, ep=ep):
            continue
        ih = _torznab_item_infohash(item)
        if not is_uncl and ih and ih not in typed_hashes:
            typed_hashes.append(ih)
        existing_keys.add(key)
        candidates.append((key, item, is_uncl, ih))

    linked_hashes: set[str] = set()
    if expected_titles is not None and typed_hashes and linked_hash_lookup is not None:
        linked_hashes = linked_hash_lookup(typed_hashes)

    rescued_keys: set[str] = set()
    for key, item, is_uncl, ih in candidates:
        if not is_uncl and ih and ih in linked_hashes:
            continue
        rescued_keys.add(key)
        primary_channel.append(item)

    if not rescued_keys:
        return primary_xml, set()
    return ET.tostring(primary_root, encoding="utf-8", xml_declaration=True), rescued_keys


def _slice_torznab_feed(
    xml_bytes: bytes,
    *,
    offset: int = 0,
    limit: Optional[int] = None,
) -> Tuple[bytes, int]:
    """Apply `offset` and `limit` to `<channel><item>` elements while preserving channel order."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return xml_bytes, 0
    channel = root.find("channel")
    if channel is None:
        return xml_bytes, 0
    items = channel.findall("item")
    start = max(0, int(offset))
    end = len(items) if limit is None else start + max(0, int(limit))
    kept = items[start:end]
    if len(kept) == len(items) and start == 0:
        return xml_bytes, len(kept)
    keep_ids = {id(it) for it in kept}
    for it in items:
        if id(it) not in keep_ids:
            channel.remove(it)
    resp_elem = channel.find(f"{{{TORZNAB_NS}}}response")
    if resp_elem is not None:
        resp_elem.set("offset", str(start))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), len(kept)


def filter_torznab_feed(
    xml_bytes: bytes,
    extract_row: Callable[[ET.Element], Dict[str, Any]],
    classify: Callable[[List[Dict[str, Any]]], Sequence[Any]],
    should_admit: Callable[[Any], Tuple[bool, str]],
    attributes: Callable[[Any], Sequence[Tuple[str, Any]]],
    *,
    isolate_adult_namespace: bool = True,
    allowed_category_ids: Optional[set[int]] = None,
    rescued_item_keys: Optional[set[str]] = None,
) -> Tuple[bytes, Dict[str, Any]]:
    """Filter a feed once, with connector-specific admission, category promotion, and annotation hooks."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return xml_bytes, {"total": 0, "admitted": 0, "blocked": 0, "blocked_reasons": {}}
    channel = root.find("channel")
    items = [] if channel is None else channel.findall("item")
    stats = {"total": len(items), "admitted": 0, "blocked": 0, "blocked_reasons": {}}
    if not items:
        return xml_bytes, stats
    predictions = classify([extract_row(item) for item in items])
    rescued = rescued_item_keys or set()
    for item, pred in zip(items, predictions):
        item_key = _torznab_item_dedup_key(item)
        is_rescued = item_key in rescued
        resolved_cat = resolve_bitmagnet_torznab_category(
            pred, isolate_adult_namespace=isolate_adult_namespace
        )
        if (
            allowed_category_ids is not None
            and 8000 not in allowed_category_ids
            and (is_rescued or is_unclassified_torznab_item(item))
        ):
            if resolved_cat is None or resolved_cat[0] not in allowed_category_ids:
                channel.remove(item)
                if is_rescued:
                    stats["total"] = max(0, stats["total"] - 1)
                else:
                    stats["blocked"] += 1
                    reasons = stats["blocked_reasons"]
                    reasons["category_mismatch"] = reasons.get("category_mismatch", 0) + 1
                continue

        admit, reason = should_admit(pred)
        if not admit:
            channel.remove(item)
            stats["blocked"] += 1
            reasons = stats["blocked_reasons"]
            reasons[reason] = reasons.get(reason, 0) + 1
            continue
        stats["admitted"] += 1
        rewrite_torznab_item_category(
            item, pred, isolate_adult_namespace=isolate_adult_namespace
        )
        for name, value in attributes(pred):
            ET.SubElement(item, f"{{{TORZNAB_NS}}}attr", name=name, value=str(value))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), stats


class JSONHandler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = 10 * 1024 * 1024) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            self._send_json(400, {"error": "invalid_content_length"})
            return None
        if length < 0 or length > max_bytes:
            status = 413 if length > max_bytes else 400
            err = "payload_too_large" if length > max_bytes else "invalid_content_length"
            self._send_json(status, {"error": err})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid_json"})
            return None
        if not isinstance(parsed, Mapping):
            self._send_json(400, {"error": "invalid_json_object"})
            return None
        return dict(parsed)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


class ClassifierConnector:
    """Shared inference, health reporting and bounded seen cache."""

    def _mark_seen(self, infohash: str) -> None:
        if not infohash:
            return
        self._seen[infohash] = None
        self._seen.move_to_end(infohash)
        while len(self._seen) > self.max_seen_cache:
            self._seen.popitem(last=False)

    def _run_batch_inference(self, rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        if not rows:
            return []
        if hasattr(self.classifier, "classify_batch"):
            raw_preds = self.classifier.classify_batch(rows)
        elif hasattr(self.classifier, "predict_batch"):
            raw_preds = self.classifier.predict_batch(rows)
        elif hasattr(self.classifier, "classify"):
            raw_preds = [self.classifier.classify(r) for r in rows]
        else:
            raw_preds = [self.classifier.predict(r) for r in rows]
        return [normalize_prediction(p, r) for p, r in zip(raw_preds, rows)]

    def health_payload(self) -> Dict[str, Any]:
        clf = self.classifier
        payload: Dict[str, Any] = {
            "status": "ok",
            "connector": self.connector_name,
            "pipeline": type(clf).__name__,
            "variant": str(getattr(clf, "variant", os.environ.get("ARMIGER_VARIANT", "ultra"))),
            "zeroCueCatalogLoaded": bool(getattr(clf, "_zero_cue_catalog", None) is not None),
            "swarmAdapterLoaded": bool(hasattr(getattr(clf, "swarm_adapter", None), "junk_encoder")),
        }
        if hasattr(clf, "health_status"):
            payload.update(clf.health_status())
        else:
            payload.update({
                "active_seq": int(getattr(clf, "active_seq", 0)),
                "active_bundle_merkle_root": getattr(clf, "active_bundle_merkle_root", None),
                "model_source": str(getattr(clf, "model_source", "baked_image")),
                "last_dht_check_ts": getattr(clf, "last_dht_check_ts", None),
                "sharing_status": clf.sharing_status() if hasattr(clf, "sharing_status") else None,
            })
        return payload


class BitmagnetConnector(ClassifierConnector):
    """Turnkey connector & Torznab pre-grab filter for stock upstream `bitmagnet-io/bitmagnet`."""

    connector_name = "bitmagnet"

    def __init__(
        self,
        classifier: Any,
        *,
        graphql_url: str = "http://localhost:3333/graphql",
        upstream_torznab_url: str = "http://localhost:3333/torznab",
        import_url: Optional[str] = None,
        graphql_transport: Optional[Callable[[str, Mapping[str, Any]], Dict[str, Any]]] = None,
        import_transport: Optional[Callable[[str, Sequence[Mapping[str, Any]]], int]] = None,
        sync_content_type_hints: bool = True,
        prune_malware_and_honeypots: bool = True,
        prune_dead_swarms: bool = False,
        isolate_adult_namespace: bool = True,
        require_english_audio: bool = False,
        allow_english_subs: bool = True,
        reject_dead_swarms: bool = True,
        max_seen_cache: int = 50_000,
        graphql_timeout: float = 10.0,
    ) -> None:
        self.classifier = classifier
        self.graphql_url = graphql_url
        self.upstream_torznab_url = upstream_torznab_url.rstrip("/")
        if import_url:
            self.import_url = import_url.rstrip("/")
        elif graphql_url.rstrip("/").endswith("/graphql"):
            self.import_url = graphql_url.rstrip("/")[: -len("/graphql")] + "/import"
        else:
            self.import_url = graphql_url.rstrip("/") + "/import"
        self._transport = graphql_transport or (
            lambda url, payload: self._default_graphql_transport(url, payload, timeout=graphql_timeout)
        )
        if import_transport is not None:
            self._import_transport = import_transport
        elif graphql_transport is None:
            self._import_transport = self._default_import_transport
        else:
            self._import_transport = lambda url, hints: len(hints)
        self.sync_content_type_hints = sync_content_type_hints
        self.prune_malware_and_honeypots = prune_malware_and_honeypots
        self.prune_dead_swarms = prune_dead_swarms
        self.isolate_adult_namespace = isolate_adult_namespace
        self.require_english_audio = require_english_audio
        self.allow_english_subs = allow_english_subs
        self.reject_dead_swarms = reject_dead_swarms
        self.max_seen_cache = max_seen_cache
        if (
            graphql_url == "http://localhost:3333/graphql"
            and graphql_transport is None
            and self.upstream_torznab_url != "http://localhost:3333/torznab"
            and self.upstream_torznab_url.endswith("/torznab")
        ):
            self.graphql_url = self.upstream_torznab_url[: -len("/torznab")] + "/graphql"
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._wave_seen: set[str] = set()
        self._hinted_hashes: OrderedDict[str, None] = OrderedDict()
        self._id_cache_lock = threading.Lock()
        self._id_title_cache: OrderedDict[Tuple[str, str, str, str], Tuple[float, List[str], Optional[int]]] = OrderedDict()

    @staticmethod
    def _default_graphql_transport(url: str, payload: Mapping[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
        if isinstance(parsed, Mapping) and parsed.get("errors"):
            raise RuntimeError(f"Bitmagnet GraphQL error: {parsed['errors']}")
        return parsed

    @staticmethod
    def _default_import_transport(
        url: str, hints: Sequence[Mapping[str, Any]], timeout: float = 15.0
    ) -> int:
        if not hints:
            return 0
        ndjson = "\n".join(json.dumps(h, separators=(",", ":")) for h in hints) + "\n"
        req = urllib.request.Request(
            url,
            data=ndjson.encode("utf-8"),
            headers={"Content-Type": "application/x-ndjson"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return len(hints)

    def _mark_hinted(self, infohash: str) -> None:
        if not infohash:
            return
        self._hinted_hashes[infohash] = None
        self._hinted_hashes.move_to_end(infohash)
        while len(self._hinted_hashes) > self.max_seen_cache:
            self._hinted_hashes.popitem(last=False)

    @staticmethod
    def _is_sourceless_synthetic_row(item: Mapping[str, Any]) -> bool:
        """Return True when a row was raw-SQL-seeded into `torrent_contents` without `torrents_torrent_sources`."""
        t_obj = item.get("torrent")
        if not isinstance(t_obj, Mapping) or "seeders" not in t_obj:
            return False
        return item.get("seeders") is not None and t_obj.get("seeders") is None

    def _infer_content_type_from_tags(self, tag_names: Sequence[str]) -> Optional[str]:
        norm_tags = {sanitize_bitmagnet_tag(t) for t in tag_names if t}
        if self.isolate_adult_namespace and "armiger-xxx" in norm_tags:
            return "xxx"
        for tag, content_type in ARMIGER_CATEGORY_TAG_TO_CONTENT_TYPE.items():
            if tag in norm_tags:
                return content_type
        return None

    @staticmethod
    def build_import_hint(
        infohash: str,
        name: str,
        size: int,
        content_type: Optional[str],
        *,
        source: str = "armiger",
    ) -> Optional[Dict[str, Any]]:
        """Build a stock Bitmagnet `POST /import` NDJSON item carrying a `contentType` hint."""
        ih = str(infohash or "").strip().lower()
        ct = str(content_type or "").strip().lower()
        clean_name = str(name or "").strip()
        if not ih or not ct or ct == "unknown" or not clean_name:
            return None
        return {
            "source": source,
            "infoHash": ih,
            "name": clean_name,
            "size": max(0, int(size or 0)),
            "contentType": ct,
        }

    def _submit_import_hints(self, hints: Sequence[Mapping[str, Any]]) -> int:
        if not hints or not self.sync_content_type_hints or not self.import_url:
            return 0
        try:
            submitted = int(self._import_transport(self.import_url, hints) or 0)
        except Exception as exc:
            print(f"[bitmagnet-connector] import hint writeback warning: {exc}", file=sys.stderr, flush=True)
            return 0
        for h in hints:
            ih = str(h.get("infoHash") or "").strip().lower()
            if ih:
                self._mark_hinted(ih)
        return submitted

    @staticmethod
    def _item_to_row(item: Mapping[str, Any], files_by_hash: Optional[Mapping[str, List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
        torrent_obj = item.get("torrent") if isinstance(item.get("torrent"), Mapping) else {}
        infohash = str(
            item.get("infoHash")
            or torrent_obj.get("infoHash")
            or item.get("info_hash")
            or item.get("infohash")
            or ""
        ).strip().lower()
        name = str(torrent_obj.get("name") or item.get("name") or item.get("title") or "")
        size = int(torrent_obj.get("size") or item.get("size") or 0)
        seeders = int(torrent_obj.get("seeders") or item.get("seeders") or 0)
        leechers = int(torrent_obj.get("leechers") or item.get("leechers") or 0)

        if files_by_hash and infohash in files_by_hash:
            files = files_by_hash[infohash]
        else:
            raw_files = item.get("files") if isinstance(item.get("files"), list) else []
            files = [
                {"path": str(f.get("path") or f.get("name") or ""), "size": int(f.get("size") or 0)}
                if isinstance(f, Mapping)
                else {"path": str(f), "size": 0}
                for f in raw_files
            ]

        file_count = int(torrent_obj.get("filesCount") or item.get("filesCount") or len(files) or 1)
        return {
            "infohash": infohash,
            "name": name,
            "size": size,
            "files": files,
            "file_count": file_count,
            "swarm": {
                "tracker_known": bool(seeders > 0 or leechers > 0),
                "tracker_seeders": seeders,
                "tracker_leechers": leechers,
                "tracker_completed": None,
            },
        }

    @staticmethod
    def build_delete_mutation(infohashes: Sequence[str]) -> Optional[Dict[str, Any]]:
        """Build stock Bitmagnet `torrent.delete(infoHashes: $infoHashes)` GraphQL payload."""
        clean = [h.strip().lower() for h in infohashes if h and h.strip()]
        if not clean:
            return None
        return {
            "query": GRAPHQL_DELETE_MUTATION,
            "variables": {"infoHashes": clean},
        }

    @staticmethod
    def build_put_tags_mutation(infohashes: Sequence[str], tag_names: Sequence[str]) -> Optional[Dict[str, Any]]:
        """Build stock Bitmagnet `torrent.putTags(infoHashes: $infoHashes, tagNames: $tagNames)` payload."""
        clean_hashes = [h.strip().lower() for h in infohashes if h and h.strip()]
        clean_tags = [
            sanitized
            for t in tag_names
            if t and (sanitized := sanitize_bitmagnet_tag(t))
        ]
        if not clean_hashes or not clean_tags:
            return None
        return {
            "query": GRAPHQL_PUT_TAGS_MUTATION,
            "variables": {
                "infoHashes": clean_hashes,
                "tagNames": list(dict.fromkeys(clean_tags)),
            },
        }

    @staticmethod
    def build_delete_tags_mutation(
        infohashes: Sequence[str], tag_names: Sequence[str]
    ) -> Optional[Dict[str, Any]]:
        """Build stock Bitmagnet `torrent.deleteTags(infoHashes: $infoHashes, tagNames: $tagNames)` payload."""
        clean_hashes = [h.strip().lower() for h in infohashes if h and h.strip()]
        clean_tags = [
            normalized
            for t in tag_names
            if t and (normalized := _NON_KEBAB_RE.sub("-", str(t).strip().lower()).strip("-"))
        ]
        if not clean_hashes or not clean_tags:
            return None
        return {
            "query": GRAPHQL_DELETE_TAGS_MUTATION,
            "variables": {
                "infoHashes": list(dict.fromkeys(clean_hashes)),
                "tagNames": list(dict.fromkeys(clean_tags)),
            },
        }

    def evaluate_batch(
        self,
        items: Sequence[Mapping[str, Any]],
        files_by_hash: Optional[Mapping[str, List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Classify a batch of Bitmagnet items and group GraphQL delete/tag mutations."""
        rows = [self._item_to_row(it, files_by_hash) for it in items]
        preds = self._run_batch_inference(rows)

        actions: List[Dict[str, Any]] = []
        delete_hashes: List[str] = []
        grouped_tags: OrderedDict[Tuple[str, ...], List[str]] = OrderedDict()
        import_hints: List[Dict[str, Any]] = []

        for item, row, pred in zip(items, rows, preds):
            ih = pred["infohash"]
            is_unsafe = (not pred["csam_safe"]) or pred["disguised_executable"] or pred["junk"] == "junk"
            is_honeypot = bool(pred["honeypot_trap"])
            is_dead = pred["viability_tier"] in DEAD_VIABILITY_TIERS

            if self.prune_malware_and_honeypots and (is_unsafe or is_honeypot):
                reason = (
                    "disguised_executable"
                    if pred["disguised_executable"]
                    else "csam_or_safety_gate"
                    if not pred["csam_safe"]
                    else "honeypot_trap"
                    if is_honeypot
                    else "junk_or_sample"
                )
                if ih:
                    delete_hashes.append(ih)
                    self._mark_seen(ih)
                actions.append({
                    "infoHash": ih,
                    "action": "delete",
                    "reason": reason,
                    "category": pred["category"],
                })
                continue

            if self.prune_dead_swarms and is_dead:
                if ih:
                    delete_hashes.append(ih)
                    self._mark_seen(ih)
                actions.append({
                    "infoHash": ih,
                    "action": "delete",
                    "reason": "dead_swarm",
                    "category": pred["category"],
                    "viabilityTier": pred["viability_tier"],
                })
                continue

            if self.isolate_adult_namespace and pred["adult"] == "adult" and pred["category"] != "xxx":
                bitmagnet_type: Optional[str] = "xxx"
            else:
                bitmagnet_type = BITMAGNET_CONTENT_TYPE_MAP.get(pred["category"])

            raw_tags = [
                f"armiger-{pred['category']}",
                f"armiger-lang-{pred['lang']}",
            ]
            if pred.get("title_language") == "non_english_title":
                raw_tags.append("armiger-title-non-english")
            elif pred.get("title_language") == "english_title":
                raw_tags.append("armiger-title-english")
            viability_tier = str(pred.get("viability_tier") or "unknown").strip().lower()
            if viability_tier and viability_tier != "unknown":
                raw_tags.append(
                    BITMAGNET_VIABILITY_TAG_MAP.get(
                        viability_tier,
                        f"armiger-viability-{viability_tier}",
                    )
                )
            if pred["anime"] == "anime":
                raw_tags.append("armiger-anime")
                if pred.get("anime_dub_status"):
                    raw_tags.append(f"armiger-dub-{pred['anime_dub_status']}")
            if pred["english_subs"] == "has_eng_subs":
                raw_tags.append("armiger-eng-subs")

            tags = [sanitize_bitmagnet_tag(t) for t in raw_tags if sanitize_bitmagnet_tag(t)]
            tag_key = tuple(dict.fromkeys(tags))
            if ih:
                grouped_tags.setdefault(tag_key, []).append(ih)
                self._mark_seen(ih)

            action_entry: Dict[str, Any] = {
                "infoHash": ih,
                "action": "tag",
                "contentType": bitmagnet_type,
                "armigerCategory": pred["category"],
                "titleLanguage": pred.get("title_language", "english_title"),
                "ownerScope": pred.get("owner_scope", "allowed_type"),
                "tags": list(tag_key),
                "viabilityTier": pred["viability_tier"],
                "mondrianPassed": pred["mondrian_passed"],
            }
            if pred.get("span_bio"):
                action_entry["spanBio"] = {
                    "title": pred["span_bio"].get("title"),
                    "year": pred["span_bio"].get("year"),
                    "episode": pred["span_bio"].get("episode"),
                }
            actions.append(action_entry)
            existing_ct = item.get("contentType")
            if (
                bitmagnet_type is not None
                and (existing_ct is None or str(existing_ct).strip().lower() in ("", "unknown"))
                and not self._is_sourceless_synthetic_row(item)
            ):
                hint = self.build_import_hint(ih, row["name"], row["size"], bitmagnet_type)
                if hint is not None:
                    import_hints.append(hint)

        put_tags_mutations = [
            mut
            for tag_tuple, hashes in grouped_tags.items()
            if (mut := self.build_put_tags_mutation(hashes, list(tag_tuple))) is not None
        ]

        return {
            "total": len(actions),
            "deletedCount": len(delete_hashes),
            "deleteInfoHashes": delete_hashes,
            "actions": actions,
            "graphqlDeleteMutation": self.build_delete_mutation(delete_hashes),
            "graphqlPutTagsMutations": put_tags_mutations,
            "importHints": import_hints,
        }

    def sync_once(self, limit: int = 100, apply_mutations: bool = True, max_pages: int = 12) -> Dict[str, Any]:
        """Poll recent torrents from stock Bitmagnet GraphQL, classify untagged items, and apply mutations."""
        page_limit = max(1, int(limit))
        max_scan_pages = max(1, int(max_pages))
        untagged_items: List[Mapping[str, Any]] = []
        need_files_hashes: List[str] = []
        queued_hashes: set[str] = set()
        above_wave_hashes: List[str] = []

        offset = 0
        pages_scanned = 0
        wave_complete = False
        legacy_put_by_tag: OrderedDict[str, List[str]] = OrderedDict()
        legacy_delete_by_tag: OrderedDict[str, List[str]] = OrderedDict()
        opportunistic_import_hints: List[Dict[str, Any]] = []
        opportunistic_hint_hashes: set[str] = set()

        while len(untagged_items) < page_limit and pages_scanned < max_scan_pages:
            search_input: Dict[str, Any] = {
                "limit": page_limit,
                "hasNextPage": True,
                "orderBy": [{"field": "updated_at", "descending": True}],
            }
            if offset > 0:
                search_input["offset"] = offset
            search_payload = {
                "query": GRAPHQL_RECENT_TORRENTS_QUERY,
                "variables": {"input": search_input},
            }
            resp = self._transport(self.graphql_url, search_payload)
            search_data = (
                resp.get("data", {})
                .get("torrentContent", {})
                .get("search", {})
            ) or {}
            raw_items = search_data.get("items") or []
            pages_scanned += 1

            if not raw_items:
                wave_complete = True
                break

            page_untagged = 0
            page_wave_seen = 0
            pending_prior_hashes: List[str] = []

            for item in raw_items:
                t_obj = item.get("torrent") if isinstance(item.get("torrent"), Mapping) else {}
                ih = str(item.get("infoHash") or t_obj.get("infoHash") or "").strip().lower()
                if not ih or ih in queued_hashes:
                    continue
                existing_tags = t_obj.get("tagNames") or []
                existing_norm = {str(t).strip().lower() for t in existing_tags if t}
                for legacy_tag, replacement_tag in LEGACY_VIABILITY_TAG_REPAIR_MAP.items():
                    if legacy_tag in existing_norm:
                        del_list = legacy_delete_by_tag.setdefault(legacy_tag, [])
                        if ih not in del_list:
                            del_list.append(ih)
                        if replacement_tag not in existing_norm:
                            put_list = legacy_put_by_tag.setdefault(replacement_tag, [])
                            if ih not in put_list:
                                put_list.append(ih)
                has_armiger_tag = any(str(t).startswith(("armiger-", "armiger:")) for t in existing_tags)
                if ih in self._seen or has_armiger_tag:
                    if has_armiger_tag:
                        self._mark_seen(ih)
                        existing_ct = item.get("contentType")
                        if (
                            self.sync_content_type_hints
                            and (existing_ct is None or str(existing_ct).strip().lower() in ("", "unknown"))
                            and ih not in self._hinted_hashes
                            and ih not in opportunistic_hint_hashes
                            and not self._is_sourceless_synthetic_row(item)
                        ):
                            inferred_ct = self._infer_content_type_from_tags(existing_tags)
                            if inferred_ct is not None:
                                hint = self.build_import_hint(
                                    ih,
                                    str(t_obj.get("name") or item.get("title") or ""),
                                    int(t_obj.get("size") or item.get("size") or 0),
                                    inferred_ct,
                                )
                                if hint is not None:
                                    opportunistic_import_hints.append(hint)
                                    opportunistic_hint_hashes.add(ih)
                    if ih in self._wave_seen:
                        page_wave_seen += 1
                        if pending_prior_hashes:
                            above_wave_hashes.extend(pending_prior_hashes)
                            pending_prior_hashes.clear()
                    else:
                        pending_prior_hashes.append(ih)
                    continue

                if pending_prior_hashes:
                    above_wave_hashes.extend(pending_prior_hashes)
                    pending_prior_hashes.clear()
                untagged_items.append(item)
                queued_hashes.add(ih)
                page_untagged += 1
                if bool(t_obj.get("hasFilesInfo")) and int(t_obj.get("filesCount") or 0) > 0:
                    need_files_hashes.append(ih)
                if len(untagged_items) >= page_limit:
                    break

            if len(untagged_items) >= page_limit:
                break

            has_next = search_data.get("hasNextPage")
            if has_next is None:
                has_next = len(raw_items) >= page_limit

            if not has_next or (page_untagged == 0 and page_wave_seen == 0) or len(pending_prior_hashes) > 0:
                wave_complete = True
                break

            offset += len(raw_items)
        else:
            if len(untagged_items) < page_limit:
                wave_complete = True

        files_by_hash: Dict[str, List[Dict[str, Any]]] = {}
        if need_files_hashes:
            files_payload = {
                "query": GRAPHQL_TORRENT_FILES_QUERY,
                "variables": {
                    "input": {
                        "infoHashes": need_files_hashes,
                        "limit": min(1000, len(need_files_hashes) * 25),
                    }
                },
            }
            files_resp = self._transport(self.graphql_url, files_payload)
            file_items = (
                files_resp.get("data", {})
                .get("torrent", {})
                .get("files", {})
                .get("items", [])
            )
            for f_item in file_items:
                f_ih = str(f_item.get("infoHash") or "").strip().lower()
                if f_ih:
                    files_by_hash.setdefault(f_ih, []).append({
                        "path": str(f_item.get("path") or ""),
                        "size": int(f_item.get("size") or 0),
                    })

        result = self.evaluate_batch(untagged_items, files_by_hash=files_by_hash)
        repair_put_mutations = [
            mut
            for replacement_tag, hashes in legacy_put_by_tag.items()
            if (mut := self.build_put_tags_mutation(hashes, [replacement_tag])) is not None
        ]
        repair_delete_mutations = [
            mut
            for legacy_tag, hashes in legacy_delete_by_tag.items()
            if (mut := self.build_delete_tags_mutation(hashes, [legacy_tag])) is not None
        ]
        if repair_delete_mutations:
            result["repairedLegacyCount"] = sum(len(h) for h in legacy_delete_by_tag.values())
            result["graphqlRepairPutTagsMutations"] = repair_put_mutations
            result["graphqlRepairDeleteTagsMutations"] = repair_delete_mutations

        combined_hints: List[Dict[str, Any]] = []
        seen_hint_hashes: set[str] = set()
        for hint in list(result.get("importHints") or []) + opportunistic_import_hints:
            h_ih = str(hint.get("infoHash") or "").strip().lower()
            if h_ih and h_ih not in seen_hint_hashes and h_ih not in self._hinted_hashes:
                seen_hint_hashes.add(h_ih)
                combined_hints.append(hint)
        result["importHints"] = combined_hints

        if apply_mutations:
            if result["graphqlDeleteMutation"] is not None:
                self._transport(self.graphql_url, result["graphqlDeleteMutation"])
            for tag_mut in result["graphqlPutTagsMutations"]:
                self._transport(self.graphql_url, tag_mut)
            for repair_put in repair_put_mutations:
                self._transport(self.graphql_url, repair_put)
            for repair_del in repair_delete_mutations:
                self._transport(self.graphql_url, repair_del)
            if combined_hints:
                result["importedHintCount"] = self._submit_import_hints(combined_hints)

        if wave_complete or not untagged_items:
            self._wave_seen.clear()
        else:
            self._wave_seen.update(above_wave_hashes)
            for act in result["actions"]:
                act_ih = str(act.get("infoHash") or "").strip().lower()
                if not act_ih:
                    continue
                if apply_mutations and act.get("action") == "delete":
                    self._wave_seen.discard(act_ih)
                else:
                    self._wave_seen.add(act_ih)
        return result

    def repair_legacy_viability_tags(
        self,
        limit: int = 500,
        max_pages: int = 20,
        apply_mutations: bool = True,
    ) -> Dict[str, Any]:
        """Find torrents carrying legacy hash-truncated viability tags and replace them with canonical tags."""
        page_limit = max(1, int(limit))
        max_scan_pages = max(1, int(max_pages))
        by_tag: Dict[str, int] = {}
        put_mutations: List[Dict[str, Any]] = []
        delete_mutations: List[Dict[str, Any]] = []
        all_complete = True

        for legacy_tag, replacement_tag in LEGACY_VIABILITY_TAG_REPAIR_MAP.items():
            offset = 0
            pages = 0
            put_hashes: List[str] = []
            delete_hashes: List[str] = []
            seen_for_tag: set[str] = set()
            has_next = False

            while pages < max_scan_pages:
                search_input: Dict[str, Any] = {
                    "limit": page_limit,
                    "hasNextPage": True,
                    "facets": {"torrentTag": {"filter": [legacy_tag]}},
                }
                if offset > 0:
                    search_input["offset"] = offset
                resp = self._transport(
                    self.graphql_url,
                    {"query": GRAPHQL_RECENT_TORRENTS_QUERY, "variables": {"input": search_input}},
                )
                search_data = (
                    resp.get("data", {})
                    .get("torrentContent", {})
                    .get("search", {})
                ) or {}
                raw_items = search_data.get("items") or []
                pages += 1

                if not raw_items:
                    has_next = False
                    break

                new_in_page = 0
                for item in raw_items:
                    t_obj = item.get("torrent") if isinstance(item.get("torrent"), Mapping) else {}
                    ih = str(item.get("infoHash") or t_obj.get("infoHash") or "").strip().lower()
                    if not ih or ih in seen_for_tag:
                        continue
                    existing_tags = t_obj.get("tagNames") or []
                    existing_norm = {str(t).strip().lower() for t in existing_tags if t}
                    if existing_norm and legacy_tag not in existing_norm:
                        continue
                    seen_for_tag.add(ih)
                    new_in_page += 1
                    delete_hashes.append(ih)
                    if replacement_tag not in existing_norm:
                        put_hashes.append(ih)

                raw_has_next = search_data.get("hasNextPage")
                has_next = (len(raw_items) >= page_limit) if raw_has_next is None else bool(raw_has_next)
                if not has_next or new_in_page == 0:
                    has_next = False
                    break
                offset += len(raw_items)

            if has_next:
                all_complete = False

            by_tag[legacy_tag] = len(delete_hashes)
            for idx in range(0, len(put_hashes), page_limit):
                chunk = put_hashes[idx : idx + page_limit]
                if (put_mut := self.build_put_tags_mutation(chunk, [replacement_tag])) is not None:
                    put_mutations.append(put_mut)
                    if apply_mutations:
                        self._transport(self.graphql_url, put_mut)
            for idx in range(0, len(delete_hashes), page_limit):
                chunk = delete_hashes[idx : idx + page_limit]
                if (del_mut := self.build_delete_tags_mutation(chunk, [legacy_tag])) is not None:
                    delete_mutations.append(del_mut)
                    if apply_mutations:
                        self._transport(self.graphql_url, del_mut)

        return {
            "repairedCount": sum(by_tag.values()),
            "byTag": by_tag,
            "complete": all_complete,
            "graphqlPutTagsMutations": put_mutations,
            "graphqlDeleteTagsMutations": delete_mutations,
        }

    def repair_unknown_content_types(
        self,
        limit: int = 500,
        max_pages: int = 20,
        apply_mutations: bool = True,
    ) -> Dict[str, Any]:
        """Backfill Bitmagnet `contentType` via `POST /import` for `Unknown` torrents already tagged `armiger-*`.

        Searches one `armiger-*` tag per request: Bitmagnet turns an OR of tag facets into one
        correlated EXISTS per tag, which times out on catalogs of tens of millions of torrents.
        `limit` is the page size and `max_pages` is the page budget for each tag (so at most
        `max_pages` requests per tag); `complete` is true only when every tag was exhausted.
        """
        page_limit = max(1, int(limit))
        max_scan_pages = max(1, int(max_pages))
        seen_hashes: set[str] = set()
        hints: List[Dict[str, Any]] = []
        by_content_type: Dict[str, int] = {}
        complete = True
        category_tags = list(ARMIGER_CATEGORY_TAG_TO_CONTENT_TYPE.keys())

        for tag in category_tags:
            offset = 0
            pages = 0
            has_next = False
            while pages < max_scan_pages:
                search_input: Dict[str, Any] = {
                    "limit": page_limit,
                    "hasNextPage": True,
                    "facets": {
                        "contentType": {"filter": [None]},
                        "torrentTag": {"filter": [tag]},
                    },
                }
                if offset > 0:
                    search_input["offset"] = offset
                resp = self._transport(
                    self.graphql_url,
                    {"query": GRAPHQL_RECENT_TORRENTS_QUERY, "variables": {"input": search_input}},
                )
                search_data = (
                    resp.get("data", {})
                    .get("torrentContent", {})
                    .get("search", {})
                ) or {}
                raw_items = search_data.get("items") or []
                pages += 1

                if not raw_items:
                    has_next = False
                    break

                unseen_in_page = 0
                hinted_in_page = 0
                new_in_page = 0
                for item in raw_items:
                    t_obj = item.get("torrent") if isinstance(item.get("torrent"), Mapping) else {}
                    ih = str(item.get("infoHash") or t_obj.get("infoHash") or "").strip().lower()
                    if not ih or ih in seen_hashes:
                        continue
                    seen_hashes.add(ih)
                    unseen_in_page += 1
                    if ih in self._hinted_hashes:
                        hinted_in_page += 1
                        continue
                    existing_ct = item.get("contentType")
                    if existing_ct is not None and str(existing_ct).strip().lower() not in ("", "unknown"):
                        continue
                    if self._is_sourceless_synthetic_row(item):
                        continue
                    existing_tags = t_obj.get("tagNames") or []
                    inferred_ct = self._infer_content_type_from_tags(existing_tags)
                    if inferred_ct is None:
                        continue
                    hint = self.build_import_hint(
                        ih,
                        str(t_obj.get("name") or item.get("title") or ""),
                        int(t_obj.get("size") or item.get("size") or 0),
                        inferred_ct,
                    )
                    if hint is not None:
                        hints.append(hint)
                        by_content_type[inferred_ct] = by_content_type.get(inferred_ct, 0) + 1
                        new_in_page += 1

                raw_has_next = search_data.get("hasNextPage")
                has_next = (len(raw_items) >= page_limit) if raw_has_next is None else bool(raw_has_next)
                if not has_next or unseen_in_page == 0 or (new_in_page == 0 and hinted_in_page == 0):
                    has_next = False
                    break
                offset += len(raw_items)

            if has_next:
                complete = False

        submitted = 0
        if apply_mutations and hints:
            for idx in range(0, len(hints), page_limit):
                submitted += self._submit_import_hints(hints[idx : idx + page_limit])

        return {
            "repairedCount": len(hints),
            "submittedCount": submitted,
            "byContentType": by_content_type,
            "complete": complete,
            "importHints": hints,
        }

    _extract_torznab_item_row = staticmethod(extract_torznab_item_row)

    def should_admit_torznab(self, pred: Mapping[str, Any]) -> Tuple[bool, str]:
        """Evaluate whether a Torznab XML item should be admitted to Prowlarr / `*Arr`."""
        if not pred["csam_safe"] or pred["disguised_executable"]:
            return False, "disguised_executable" if pred["disguised_executable"] else "csam_or_safety_blocked"
        if pred["honeypot_trap"]:
            return False, "honeypot_trap_blocked"
        if pred["junk"] == "junk" or not pred["mondrian_passed"]:
            return False, "mondrian_gate_blocked"
        if self.reject_dead_swarms and pred["viability_tier"] in DEAD_VIABILITY_TIERS:
            return False, "dead_swarm_blocked"
        if self.require_english_audio and pred["lang"] == "non_english":
            has_subs = pred["english_subs"] == "has_eng_subs"
            if not (self.allow_english_subs and has_subs):
                return False, "non_english_audio_blocked"
        return True, "admitted"

    def filter_torznab_xml(
        self,
        xml_bytes: bytes,
        *,
        allowed_category_ids: Optional[set[int]] = None,
        rescued_item_keys: Optional[set[str]] = None,
    ) -> Tuple[bytes, Dict[str, Any]]:
        return filter_torznab_feed(
            xml_bytes,
            self._extract_torznab_item_row,
            self._run_batch_inference,
            self.should_admit_torznab,
            lambda pred: (
                ("armiger_category", pred["category"]),
                ("armiger_lang", pred["lang"]),
                ("armiger_title_lang", pred.get("title_language", "english_title")),
                ("armiger_viability", pred["viability_tier"]),
                ("armiger_survival_prob", f"{float(pred.get('survival_net_prob', pred['viability_prob'])):.4f}"),
            ),
            isolate_adult_namespace=self.isolate_adult_namespace,
            allowed_category_ids=allowed_category_ids,
            rescued_item_keys=rescued_item_keys,
        )


    @staticmethod
    def _extract_primary_infohashes(xml_bytes: bytes, max_hashes: int = 3) -> List[str]:
        try:
            root = ET.fromstring(xml_bytes)
        except ET.ParseError:
            return []
        hashes: List[str] = []
        for item in root.findall("./channel/item"):
            ih = ""
            for attr in item.findall(f"{{{TORZNAB_NS}}}attr"):
                if (attr.attrib.get("name") or "").strip().lower() == "infohash":
                    ih = (attr.attrib.get("value") or "").strip().lower()
                    break
            if not ih:
                guid = (item.findtext("guid") or "").strip().lower()
                if len(guid) == 40 and all(c in "0123456789abcdef" for c in guid):
                    ih = guid
            if len(ih) == 40 and ih not in hashes:
                hashes.append(ih)
                if len(hashes) >= max_hashes:
                    break
        return hashes

    @staticmethod
    def _content_item_matches_external_ids(
        item: Mapping[str, Any],
        expected_types: Optional[set[str]],
        imdb_norm: str,
        tmdb_norm: str,
        tvdb_norm: str,
    ) -> Optional[Tuple[List[str], Optional[int]]]:
        content = item.get("content")
        if not isinstance(content, Mapping):
            return None
        ct = str(item.get("contentType") or "").strip().lower()
        if expected_types and ct and ct not in expected_types:
            return None
        c_source = str(item.get("contentSource") or "").strip().lower()
        c_id = str(item.get("contentId") or "").strip()

        matched_id = False
        if tmdb_norm and c_source == "tmdb" and c_id == tmdb_norm:
            matched_id = True
        if imdb_norm and c_source == "imdb" and c_id.lower() == imdb_norm:
            matched_id = True
        if tvdb_norm and c_source == "tvdb" and c_id == tvdb_norm:
            matched_id = True

        if not matched_id:
            for attr in content.get("attributes") or ():
                if not isinstance(attr, Mapping) or str(attr.get("key") or "").strip() != "id":
                    continue
                a_src = str(attr.get("source") or "").strip().lower()
                a_val = str(attr.get("value") or "").strip()
                if imdb_norm and a_src == "imdb" and (a_val.lower() == imdb_norm or f"tt{a_val}".lower() == imdb_norm):
                    matched_id = True
                    break
                if tvdb_norm and a_src == "tvdb" and a_val == tvdb_norm:
                    matched_id = True
                    break
                if tmdb_norm and a_src == "tmdb" and a_val == tmdb_norm:
                    matched_id = True
                    break

        if not matched_id:
            return None

        titles: List[str] = []
        for field_name in ("title", "originalTitle"):
            val = str(content.get(field_name) or "").strip()
            if val and val not in titles:
                titles.append(val)
        if not titles:
            return None
        raw_year = content.get("releaseYear")
        year = int(raw_year) if isinstance(raw_year, int) and raw_year > 0 else (
            int(str(raw_year)) if str(raw_year or "").isdigit() else None
        )
        return titles, year

    def resolve_content_by_external_ids(
        self,
        t_param: str,
        *,
        imdbid: Optional[str] = None,
        tmdbid: Optional[str] = None,
        tvdbid: Optional[str] = None,
        primary_xml: Optional[bytes] = None,
        torznab_subpath: str = "",
        pass_params: Sequence[Tuple[str, str]] = (),
        had_episode_filter: bool = False,
    ) -> Tuple[List[str], Optional[int]]:
        """Resolve external IDs (`imdbid`, `tmdbid`, `tvdbid`) to canonical titles via Bitmagnet GraphQL."""
        t_clean = (t_param or "").strip().lower()
        imdb_raw = (imdbid or "").strip()
        imdb_norm = ""
        if imdb_raw:
            imdb_norm = f"tt{imdb_raw}" if imdb_raw.isdigit() else imdb_raw.lower()
        tmdb_norm = (tmdbid or "").strip()
        tvdb_norm = "" if t_clean in ("movie", "movies") else (tvdbid or "").strip()
        if not (imdb_norm or tmdb_norm or tvdb_norm) or not self.graphql_url:
            return [], None

        cache_key = (t_clean, imdb_norm, tmdb_norm, tvdb_norm)
        now = time.monotonic()
        with self._id_cache_lock:
            cached = self._id_title_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < 600.0:
                self._id_title_cache.move_to_end(cache_key)
                return list(cached[1]), cached[2]

        expected_types: Optional[set[str]] = None
        if t_clean in ("tvsearch", "tv"):
            expected_types = {"tv_show"}
        elif t_clean in ("movie", "movies"):
            expected_types = {"movie"}

        def _query_graphql(search_input: Dict[str, Any]) -> Optional[Tuple[List[str], Optional[int]]]:
            try:
                resp = self._transport(
                    self.graphql_url,
                    {"query": GRAPHQL_RESOLVE_CONTENT_QUERY, "variables": {"input": search_input}},
                )
            except Exception:
                return None
            items = (
                ((resp or {}).get("data") or {})
                .get("torrentContent", {})
                .get("search", {})
                .get("items")
            ) or []
            merged_titles: List[str] = []
            resolved_year: Optional[int] = None
            for it in items:
                if not isinstance(it, Mapping):
                    continue
                found = self._content_item_matches_external_ids(
                    it, expected_types, imdb_norm, tmdb_norm, tvdb_norm
                )
                if found is not None:
                    for t_str in found[0]:
                        if t_str not in merged_titles:
                            merged_titles.append(t_str)
                    if resolved_year is None and found[1] is not None:
                        resolved_year = found[1]
            if merged_titles:
                return merged_titles, resolved_year
            return None

        # 1. Fast path: inspect infoHashes already returned by the primary Torznab ID call.
        primary_hashes = self._extract_primary_infohashes(primary_xml) if primary_xml else []
        if primary_hashes:
            resolved = _query_graphql({"infoHashes": primary_hashes, "limit": len(primary_hashes)})
            if resolved is not None:
                with self._id_cache_lock:
                    self._id_title_cache[cache_key] = (now, list(resolved[0]), resolved[1])
                    while len(self._id_title_cache) > 512:
                        self._id_title_cache.popitem(last=False)
                return resolved

        # 2. Search GraphQL `torrentContent` by external ID token (IMDb/TVDB attributes are in `tsv`).
        facet_filter: Dict[str, Any] = {}
        if expected_types and len(expected_types) == 1:
            facet_filter = {"facets": {"contentType": {"filter": list(expected_types)}}}
        for token in (imdb_norm, tvdb_norm, tmdb_norm):
            if not token:
                continue
            safe_tok = token.replace('"', " ").strip()
            if not safe_tok:
                continue
            resolved = _query_graphql({"queryString": f'"{safe_tok}"', "limit": 5, **facet_filter})
            if resolved is not None:
                with self._id_cache_lock:
                    self._id_title_cache[cache_key] = (now, list(resolved[0]), resolved[1])
                    while len(self._id_title_cache) > 512:
                        self._id_title_cache.popitem(last=False)
                return resolved

        # 3. If the original request filtered by season/ep (so 0 linked rows matched that episode,
        #    while another season of the show IS linked by ID in Bitmagnet), probe 1 linked row without season/ep.
        if had_episode_filter and not primary_hashes and self.upstream_torznab_url:
            probe_pairs = [
                (k, v)
                for k, v in pass_params
                if k.lower() not in ("season", "ep", "limit", "offset", "q")
            ]
            probe_pairs.append(("limit", "1"))
            probe_url = f"{self.upstream_torznab_url}{torznab_subpath}?{urllib.parse.urlencode(probe_pairs)}"
            try:
                req = urllib.request.Request(probe_url, method="GET")
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    probe_hashes = self._extract_primary_infohashes(resp.read(), max_hashes=1)
                if probe_hashes:
                    resolved = _query_graphql({"infoHashes": probe_hashes, "limit": 1})
                    if resolved is not None:
                        with self._id_cache_lock:
                            self._id_title_cache[cache_key] = (now, list(resolved[0]), resolved[1])
                            while len(self._id_title_cache) > 512:
                                self._id_title_cache.popitem(last=False)
                        return resolved
            except Exception:
                pass

        return [], None

    def find_linked_infohashes(self, info_hashes: Sequence[str]) -> set[str]:
        """Return the subset of `info_hashes` that already carry a non-empty `contentId` in Bitmagnet."""
        unique = list(dict.fromkeys(h.strip().lower() for h in info_hashes if h and len(h.strip()) == 40))
        if not unique or not self.graphql_url:
            return set()
        try:
            resp = self._transport(
                self.graphql_url,
                {"query": GRAPHQL_RESOLVE_CONTENT_QUERY, "variables": {"input": {"infoHashes": unique, "limit": len(unique)}}},
            )
        except Exception:
            return set(unique)
        items = (
            ((resp or {}).get("data") or {})
            .get("torrentContent", {})
            .get("search", {})
            .get("items")
        ) or []
        linked: set[str] = set()
        for it in items:
            if not isinstance(it, Mapping):
                continue
            ih = str(it.get("infoHash") or "").strip().lower()
            cid = str(it.get("contentId") or "").strip()
            if ih and cid:
                linked.add(ih)
        return linked


def create_server(connector: BitmagnetConnector, host: str = "127.0.0.1", port: int = 8096) -> ThreadingHTTPServer:
    """Create a lightweight HTTP server exposing `/healthz`, `/v1/bitmagnet/classify`, and `/torznab`."""

    class Handler(JSONHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._send_json(200, connector.health_payload())
                return

            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path.startswith("/torznab") or parsed.path.startswith("/api"):
                params = urllib.parse.parse_qs(parsed.query)
                parsed_qsl = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                t_param = (params.get("t") or [""])[0].lower()
                subpath = parsed.path[len("/torznab"):] if parsed.path.startswith("/torznab") else parsed.path

                imdb_val = (params.get("imdbid") or [""])[0].strip()
                tmdb_val = (params.get("tmdbid") or [""])[0].strip()
                tvdb_val = (params.get("tvdbid") or [""])[0].strip()
                has_ext_id = bool(imdb_val or tmdb_val or tvdb_val)

                raw_limit = (params.get("limit") or [""])[0].strip()
                raw_offset = (params.get("offset") or [""])[0].strip()
                req_limit = int(raw_limit) if raw_limit.isdigit() else None
                req_offset = int(raw_offset) if raw_offset.isdigit() else 0

                repage_ext_id = has_ext_id and req_offset > 0 and (req_offset + (req_limit or 100)) <= 500
                if repage_ext_id:
                    up_pairs = [(k, v) for k, v in parsed_qsl if k.lower() not in ("limit", "offset")]
                    up_pairs.append(("limit", str(req_offset + (req_limit or 100))))
                    target = f"{connector.upstream_torznab_url}{subpath}?{urllib.parse.urlencode(up_pairs)}"
                else:
                    target = f"{connector.upstream_torznab_url}{subpath}"
                    if parsed.query:
                        target = f"{target}?{parsed.query}"
                try:
                    req = urllib.request.Request(target, method="GET")
                    with urllib.request.urlopen(req, timeout=15.0) as resp:
                        raw_xml = resp.read()
                        content_type = resp.headers.get("Content-Type", "application/rss+xml; charset=utf-8")
                except Exception as exc:
                    self._send_json(502, {"error": "upstream_torznab_error", "detail": str(exc)})
                    return

                if t_param in ("caps", ""):
                    out_bytes = raw_xml
                    stats = {"total": 0, "admitted": 0, "blocked": 0}
                else:
                    allowed_cat_ids = parse_requested_torznab_categories(t_param, params.get("cat"))
                    rescued_keys: set[str] = set()
                    season_val = (params.get("season") or [None])[0]
                    ep_val = (params.get("ep") or [None])[0]

                    if allowed_cat_ids is not None and 8000 not in allowed_cat_ids:
                        if not has_ext_id:
                            fb_pairs = [
                                (k, v)
                                for k, v in parsed_qsl
                                if k.lower() not in ("t", "cat", "season", "ep")
                            ]
                            fb_pairs.insert(0, ("t", "search"))
                            fb_query = urllib.parse.urlencode(fb_pairs)
                            fb_target = f"{connector.upstream_torznab_url}{subpath}?{fb_query}"
                            if fb_target != target:
                                try:
                                    fb_req = urllib.request.Request(fb_target, method="GET")
                                    with urllib.request.urlopen(fb_req, timeout=15.0) as fb_resp:
                                        fb_xml = fb_resp.read()
                                    raw_xml, rescued_keys = merge_unclassified_torznab_items(
                                        raw_xml,
                                        fb_xml,
                                        season=season_val,
                                        ep=ep_val,
                                    )
                                except Exception:
                                    pass
                        else:
                            resolved_titles, resolved_year = connector.resolve_content_by_external_ids(
                                t_param,
                                imdbid=imdb_val,
                                tmdbid=tmdb_val,
                                tvdbid=tvdb_val,
                                primary_xml=raw_xml,
                                torznab_subpath=subpath,
                                pass_params=parsed_qsl,
                                had_episode_filter=bool(season_val or ep_val),
                            )
                            if resolved_titles:
                                fb_limit = min(500, max(100, (req_limit or 100) + req_offset))
                                fb_pairs = [
                                    (k, v)
                                    for k, v in parsed_qsl
                                    if k.lower() not in (
                                        "t", "cat", "imdbid", "tmdbid", "tvdbid",
                                        "season", "ep", "q", "limit", "offset",
                                    )
                                ]
                                fb_pairs.insert(0, ("t", "search"))
                                fb_pairs.append(("q", resolved_titles[0]))
                                fb_pairs.append(("limit", str(fb_limit)))
                                fb_target = f"{connector.upstream_torznab_url}{subpath}?{urllib.parse.urlencode(fb_pairs)}"
                                try:
                                    fb_req = urllib.request.Request(fb_target, method="GET")
                                    with urllib.request.urlopen(fb_req, timeout=15.0) as fb_resp:
                                        fb_xml = fb_resp.read()
                                    raw_xml, rescued_keys = merge_unclassified_torznab_items(
                                        raw_xml,
                                        fb_xml,
                                        season=season_val,
                                        ep=ep_val,
                                        expected_titles=resolved_titles,
                                        expected_year=resolved_year,
                                        is_tv=(5000 in allowed_cat_ids),
                                        allowed_category_ids=allowed_cat_ids,
                                        linked_hash_lookup=connector.find_linked_infohashes,
                                    )
                                except Exception:
                                    pass

                    out_bytes, stats = connector.filter_torznab_xml(
                        raw_xml,
                        allowed_category_ids=allowed_cat_ids,
                        rescued_item_keys=rescued_keys,
                    )
                    if has_ext_id and (repage_ext_id or req_limit is not None):
                        out_bytes, kept_count = _slice_torznab_feed(
                            out_bytes,
                            offset=req_offset if repage_ext_id else 0,
                            limit=req_limit,
                        )
                        stats["admitted"] = kept_count

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("X-Armiger-Total", str(stats["total"]))
                self.send_header("X-Armiger-Admitted", str(stats["admitted"]))
                self.send_header("X-Armiger-Blocked", str(stats["blocked"]))
                self.send_header("Content-Length", str(len(out_bytes)))
                self.end_headers()
                self.wfile.write(out_bytes)
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            payload = self._read_json_body()
            if payload is None:
                return
            if self.path == "/v1/bitmagnet/classify":
                items = payload.get("torrents") or payload.get("items") or []
                result = connector.evaluate_batch(items)
                if payload.get("applyMutations") and connector.graphql_url:
                    if result["graphqlDeleteMutation"] is not None:
                        connector._transport(connector.graphql_url, result["graphqlDeleteMutation"])
                    for tag_mut in result["graphqlPutTagsMutations"]:
                        connector._transport(connector.graphql_url, tag_mut)
                    if result.get("importHints"):
                        connector._submit_import_hints(result["importHints"])
                self._send_json(200, result)
            elif self.path == "/v1/bitmagnet/repair-tags":
                limit = int(payload.get("limit") or 500)
                max_pages = int(payload.get("maxPages") or 20)
                apply_mutations = bool(payload.get("applyMutations", True) and connector.graphql_url)
                result = connector.repair_legacy_viability_tags(
                    limit=limit,
                    max_pages=max_pages,
                    apply_mutations=apply_mutations,
                )
                self._send_json(200, result)
            elif self.path == "/v1/bitmagnet/repair-content-types":
                limit = int(payload.get("limit") or 500)
                max_pages = int(payload.get("maxPages") or 20)
                apply_mutations = bool(payload.get("applyMutations", True) and connector.graphql_url)
                result = connector.repair_unknown_content_types(
                    limit=limit,
                    max_pages=max_pages,
                    apply_mutations=apply_mutations,
                )
                self._send_json(200, result)
            else:
                self._send_json(404, {"error": "not_found"})

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    model_dir = os.environ.get("ARMIGER_MODEL_DIR", ".")
    variant = os.environ.get("ARMIGER_VARIANT", "ultra")
    auto_download = os.environ.get("ARMIGER_AUTO_DOWNLOAD", "true").lower() == "true"
    graphql_url = os.environ.get("BITMAGNET_GRAPHQL_URL", "http://localhost:3333/graphql")
    upstream_torznab_url = os.environ.get("UPSTREAM_TORZNAB_URL", "http://localhost:3333/torznab")
    poll_interval = float(os.environ.get("BITMAGNET_POLL_SECONDS", "5.0"))
    batch_size = int(os.environ.get("BITMAGNET_BATCH_SIZE", "100"))
    graphql_timeout = float(os.environ.get("BITMAGNET_GRAPHQL_TIMEOUT_SECONDS", "10"))
    if not 0 < graphql_timeout < float("inf"):  # also rejects nan
        raise SystemExit("BITMAGNET_GRAPHQL_TIMEOUT_SECONDS must be a positive number of seconds")
    mode = os.environ.get("ARMIGER_CONNECTOR_MODE", "both").strip().lower()

    clf = load_armiger_classifier(model_dir, variant=variant, auto_download=auto_download)
    import_url = os.environ.get("BITMAGNET_IMPORT_URL") or None
    sync_content_type = os.environ.get("ARMIGER_SYNC_CONTENT_TYPE", "true").lower() == "true"
    connector = BitmagnetConnector(
        clf,
        graphql_url=graphql_url,
        upstream_torznab_url=upstream_torznab_url,
        import_url=import_url,
        sync_content_type_hints=sync_content_type,
        prune_malware_and_honeypots=os.environ.get("ARMIGER_PRUNE_MALWARE", "true").lower() == "true",
        prune_dead_swarms=os.environ.get("ARMIGER_PRUNE_DEAD_SWARMS", "false").lower() == "true",
        require_english_audio=os.environ.get("ARMIGER_REQUIRE_ENGLISH_AUDIO", "false").lower() == "true",
        allow_english_subs=os.environ.get("ARMIGER_ALLOW_ENGLISH_SUBS", "true").lower() == "true",
        reject_dead_swarms=os.environ.get("ARMIGER_REJECT_DEAD_SWARMS", "true").lower() == "true",
        graphql_timeout=graphql_timeout,
    )

    host = os.environ.get("ARMIGER_CONNECTOR_HOST") or os.environ.get("ARMIGER_BRIDGE_HOST") or "0.0.0.0"
    port = int(os.environ.get("ARMIGER_CONNECTOR_PORT") or os.environ.get("ARMIGER_BRIDGE_PORT") or "8096")
    proxy_port = int(os.environ.get("ARMIGER_PROXY_PORT", "8097"))
    enable_proxy_port = os.environ.get("ARMIGER_ENABLE_TORZNAB_PROXY", "true").lower() == "true"

    if mode == "http":
        if enable_proxy_port and proxy_port > 0 and proxy_port != port:
            proxy_srv = create_server(connector, host=host, port=proxy_port)
            threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
            print(f"Armiger Torznab pre-grab proxy listening on {host}:{proxy_port}", flush=True)
        srv = create_server(connector, host=host, port=port)
        print(f"Armiger Bitmagnet HTTP connector listening on {host}:{port}", flush=True)
        srv.serve_forever()
        return

    if mode == "both":
        srv = create_server(connector, host=host, port=port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"Armiger Bitmagnet HTTP connector listening on {host}:{port}", flush=True)
        if enable_proxy_port and proxy_port > 0 and proxy_port != port:
            proxy_srv = create_server(connector, host=host, port=proxy_port)
            threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
            print(f"Armiger Torznab pre-grab proxy listening on {host}:{proxy_port}", flush=True)

    print(
        f"Armiger Bitmagnet poller connected to {graphql_url} "
        f"(variant={variant}, interval={poll_interval}s, batch={batch_size}, timeout={graphql_timeout}s)",
        flush=True,
    )
    legacy_repair_done = False
    content_type_repair_done = not sync_content_type
    while True:
        try:
            if not legacy_repair_done:
                repair_res = connector.repair_legacy_viability_tags(
                    limit=max(100, batch_size),
                    apply_mutations=True,
                )
                if repair_res["repairedCount"] > 0:
                    print(
                        f"[bitmagnet-connector] repaired {repair_res['repairedCount']} "
                        f"legacy viability tag assignments ({repair_res['byTag']})",
                        flush=True,
                    )
                if repair_res.get("complete", True):
                    legacy_repair_done = True
            if not content_type_repair_done:
                try:
                    ct_res = connector.repair_unknown_content_types(
                        limit=max(100, batch_size),
                        apply_mutations=True,
                    )
                    if ct_res["repairedCount"] > 0:
                        print(
                            f"[bitmagnet-connector] backfilled {ct_res['repairedCount']} "
                            f"unknown contentType hints ({ct_res['byContentType']})",
                            flush=True,
                        )
                    if ct_res.get("complete", True):
                        content_type_repair_done = True
                except Exception as exc:
                    # A failed repair must not starve classification; retry next cycle.
                    print(f"[bitmagnet-connector] contentType repair error: {exc}", file=sys.stderr, flush=True)
            connector.sync_once(limit=batch_size, apply_mutations=True)
        except Exception as exc:
            print(f"[bitmagnet-connector] poll error: {exc}", file=sys.stderr, flush=True)
        time.sleep(poll_interval)


if __name__ == "__main__":
    main()
