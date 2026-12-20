"""Build and manage versioned derived-data release bundles.

Top-level ``data/derived/*.json`` files are generated release data. This
script builds, validates, downloads, and stages the release artifacts
that hydrate local checkouts and GitHub Pages deployments.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:
    from data_paths import DERIVED, ROOT
except ModuleNotFoundError:  # package import path used by tests
    from scripts.data_paths import DERIVED, ROOT

DIST = ROOT / "dist" / "data-packages"

CONTRACT = "bcf-visualization-data"
CONTRACT_VERSION = 1
MANIFEST_SCHEMA_VERSION = 1
PACKAGE_PREFIX = "bcf-visualization"
SMOKE_STATUSES = {"passed", "failed", "unknown"}

RUNTIME_REQUIRED = ["visualization_facts"]
# Optional runtime inputs: shipped in the tarball so deploy-pages.yml can
# regenerate the constellation-index HTML pages (web/constellations/) on
# webapp-only redeploys without rebuilding upstream data. These three
# files are the inputs to scripts/scaffold_constellation_pages.py.
RUNTIME_OPTIONAL = [
    "perk_directory",
    "constellation_lifecycle",
    "constellation_wireframes",
]
DEV_BUNDLE_MANIFEST_NAME = "_dev_data_package.json"
SOURCE_EPUB_METADATA_NAME = "Brocktons_Celestial_Forge.source.json"
PACKAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
DATA_RELEASE_RE = re.compile(
    r"^(?:data-v\d{8}\.\d+|bcf-visualization-data-v\d{8}\.\d+-ch\d+-[A-Za-z0-9_.-]+)$"
)
WORKFLOW_DEFAULT_TAG_RE = re.compile(
    r"\b(?:DEFAULT_DATA_BUNDLE_TAG|default):\s*['\"]?([^'\"\s]+)"
)
DEFAULT_DEPLOYED_PACKAGES_URL = (
    "https://deinspanjer.github.io/bcf-visualization/data/packages.json"
)


@dataclass(frozen=True)
class PackageOutputs:
    release_tag: str
    runtime_tar: Path
    dev_tar: Path
    checksums_path: Path


@dataclass(frozen=True)
class StoryFreshness:
    chapter_ordinal: int
    chapter_num: str
    chapter_title: str


@dataclass(frozen=True)
class CleanupPlan:
    delete_candidates: list[str]
    protected_tags: dict[str, list[str]]


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _today() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%d")


def _git_commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _top_level_json_files(source_dir: Path) -> list[Path]:
    return sorted(
        path for path in source_dir.glob("*.json")
        if path.name not in {"data_package.json", DEV_BUNDLE_MANIFEST_NAME}
    )


def _file_meta(source_dir: Path, path: Path) -> dict:
    doc = _read_json(path)
    rel = path.relative_to(source_dir).as_posix()
    return {
        "path": rel,
        "schema": path.stem,
        "schema_version": doc.get("schema_version"),
        "size_bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _safe_id_token(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    token = token.strip(".-")
    if not token:
        raise ValueError(f"could not build safe id token from {value!r}")
    return token


def _story_freshness(source_dir: Path) -> StoryFreshness:
    visualization_facts = _read_json(source_dir / "visualization_facts.json")
    chapters = visualization_facts.get("chapters") or []
    if not chapters:
        raise ValueError("visualization_facts.json has no chapters")
    last = chapters[-1]
    chapter_num = str(last.get("chapter_num") or "").strip()
    if not chapter_num:
        raise ValueError("latest chapter has no chapter_num")
    return StoryFreshness(
        chapter_ordinal=len(chapters),
        chapter_num=chapter_num,
        chapter_title=str(last.get("full_title") or chapter_num),
    )


def _chapter_facts_story(source_dir: Path) -> StoryFreshness | None:
    path = source_dir / "chapter_facts.json"
    if not path.exists():
        return None
    chapter_facts = _read_json(path)
    chapters = chapter_facts.get("chapters") or []
    if not chapters:
        raise ValueError("chapter_facts.json has no chapters")
    last = chapters[-1]
    chapter_num = str(last.get("chapter_num") or "").strip()
    if not chapter_num:
        raise ValueError("latest chapter_facts chapter has no chapter_num")
    return StoryFreshness(
        chapter_ordinal=len(chapters),
        chapter_num=chapter_num,
        chapter_title=str(last.get("full_title") or chapter_num),
    )


def _source_epub_metadata_path(source_dir: Path) -> Path | None:
    source_dir = source_dir.resolve()
    if source_dir.name == "derived" and source_dir.parent.name == "data":
        return source_dir.parent / "raw" / SOURCE_EPUB_METADATA_NAME
    return None


def _source_epub_metadata(source_dir: Path) -> dict | None:
    path = _source_epub_metadata_path(source_dir)
    if path is None or not path.exists():
        return None
    raw = _read_json(path)
    metadata = {
        "source_kind": raw.get("source_kind"),
        "private_source_commit": raw.get("private_source_commit"),
        "epub_sha256": raw.get("epub_sha256"),
        "chapter_count": raw.get("chapter_count"),
        "last_chapter_num": raw.get("last_chapter_num"),
        "last_chapter_title": raw.get("last_chapter_title"),
    }
    required = [
        "source_kind",
        "epub_sha256",
        "chapter_count",
        "last_chapter_num",
        "last_chapter_title",
    ]
    missing = [name for name in required if metadata.get(name) in (None, "")]
    if missing:
        try:
            display_path = path.relative_to(ROOT)
        except ValueError:
            display_path = path
        raise ValueError(
            f"{display_path} missing source EPUB fields: {', '.join(missing)}"
        )
    return metadata


def _validate_source_epub_story(
    *,
    source_dir: Path,
    story: StoryFreshness,
    source_epub: dict | None,
) -> None:
    if not source_epub:
        return
    chapter_count = int(source_epub["chapter_count"])
    last_num = str(source_epub["last_chapter_num"])
    last_title = str(source_epub["last_chapter_title"])
    if chapter_count != story.chapter_ordinal:
        raise ValueError(
            f"source EPUB chapter_count {chapter_count} does not match "
            f"package story_chapter_ordinal {story.chapter_ordinal}"
        )
    if last_num != story.chapter_num:
        raise ValueError(
            f"source EPUB last_chapter_num {last_num!r} does not match "
            f"package story_chapter_num {story.chapter_num!r}"
        )
    if last_title != story.chapter_title:
        raise ValueError(
            f"source EPUB last_chapter_title {last_title!r} does not match "
            f"package story_chapter_title {story.chapter_title!r}"
        )
    chapter_facts_story = _chapter_facts_story(source_dir)
    if chapter_facts_story and chapter_facts_story != story:
        raise ValueError(
            "chapter_facts.json latest story does not match package story fields"
        )


def _bootstrap_story_freshness(source_dir: Path) -> StoryFreshness:
    chapter_facts = _read_json(source_dir / "chapter_facts.json")
    chapters = chapter_facts.get("chapters") or []
    if not chapters:
        raise ValueError("chapter_facts.json has no chapters")
    last = chapters[-1]
    chapter_num = str(last.get("chapter_num") or "").strip()
    if not chapter_num:
        raise ValueError("latest chapter has no chapter_num")
    return StoryFreshness(
        chapter_ordinal=len(chapters),
        chapter_num=chapter_num,
        chapter_title=str(last.get("full_title") or chapter_num),
    )


def _version_slug(
    *,
    package_date: str,
    build_number: int,
    story: StoryFreshness,
) -> str:
    return (
        f"v{package_date}.{build_number}"
        f"-ch{story.chapter_ordinal}-{_safe_id_token(story.chapter_num)}"
    )


def _release_tag(*, package_date: str, build_number: int, story: StoryFreshness) -> str:
    return f"{PACKAGE_PREFIX}-data-{_version_slug(package_date=package_date, build_number=build_number, story=story)}"


def _package_id(
    *,
    package_kind: str,
    package_date: str,
    build_number: int,
    story: StoryFreshness,
) -> str:
    return f"{PACKAGE_PREFIX}-{package_kind}-{_version_slug(package_date=package_date, build_number=build_number, story=story)}"


def _version_label(*, package_date: str, build_number: int, story: StoryFreshness) -> str:
    return f"BCF data {package_date}.{build_number}"


def _curation_review_freshness(source_dir: Path) -> StoryFreshness | None:
    marker_path = source_dir.parent / "manual" / "chapter_roll_overrides.json"
    if not marker_path.exists():
        return None
    try:
        marker_doc = _read_json(marker_path)
    except Exception:
        return None
    marker = marker_doc.get("association_review")
    if not isinstance(marker, dict):
        return None
    reviewed_chapter_num = marker.get("reviewed_through_chapter_num")
    if reviewed_chapter_num is None:
        return None
    reviewed_chapter_num = str(reviewed_chapter_num)
    try:
        chapters = _read_json(source_dir / "chapter_facts.json").get("chapters") or []
    except Exception:
        return None
    for ordinal, chapter in enumerate(chapters, start=1):
        if str(chapter.get("chapter_num")) != reviewed_chapter_num:
            continue
        return StoryFreshness(
            chapter_ordinal=ordinal,
            chapter_num=reviewed_chapter_num,
            chapter_title=str(chapter.get("full_title") or reviewed_chapter_num),
        )
    return None


def _version_description(
    *,
    story: StoryFreshness,
    curation_review: StoryFreshness | None,
) -> str:
    parts = [f"story data through ch {story.chapter_ordinal} / {story.chapter_num}"]
    if curation_review is not None:
        parts.append(
            "curation data through ch "
            f"{curation_review.chapter_ordinal} / {curation_review.chapter_num}"
        )
    return "; ".join(parts)


def _safe_manifest_path(path: str) -> Path:
    rel = Path(path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe manifest file path: {path}")
    return rel


def validate_package_dir(
    package_dir: Path,
    *,
    expected_bundle_class: str | None = None,
) -> dict:
    manifest = _read_json(package_dir / "data_package.json")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(
            "unsupported manifest schema_version: "
            f"{manifest.get('schema_version')}"
        )
    if manifest.get("contract") != CONTRACT:
        raise ValueError(f"unsupported data package contract: {manifest.get('contract')}")
    if manifest.get("contract_version") != CONTRACT_VERSION:
        raise ValueError(
            "unsupported data package contract_version: "
            f"{manifest.get('contract_version')}"
        )
    if expected_bundle_class and manifest.get("bundle_class") != expected_bundle_class:
        raise ValueError(
            f"expected {expected_bundle_class} bundle, "
            f"found {manifest.get('bundle_class')}"
        )
    package_id = manifest.get("package_id")
    if not isinstance(package_id, str) or not PACKAGE_ID_RE.match(package_id):
        raise ValueError(f"unsafe package id: {package_id}")

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("data package manifest has no files")
    web = manifest.get("entrypoints", {}).get("web", {})
    required = web.get("required", [])
    if manifest.get("bundle_class") == "pages-runtime":
        missing = [name for name in RUNTIME_REQUIRED if name not in required or name not in files]
        if missing:
            raise ValueError(f"runtime package missing required files: {', '.join(missing)}")

    for name, meta in files.items():
        if not isinstance(meta, dict):
            raise ValueError(f"invalid file metadata for {name}")
        rel = _safe_manifest_path(str(meta.get("path", "")))
        path = package_dir / rel
        if not path.is_file():
            raise FileNotFoundError(f"package file is missing: {rel.as_posix()}")
        size = path.stat().st_size
        if meta.get("size_bytes") != size:
            raise ValueError(f"package file size mismatch: {rel.as_posix()}")
        digest = _sha256(path)
        if meta.get("sha256") != digest:
            raise ValueError(f"package file hash mismatch: {rel.as_posix()}")
        doc = _read_json(path)
        expected_schema_version = meta.get("schema_version")
        if expected_schema_version is None:
            continue
        if expected_schema_version != doc.get("schema_version"):
            raise ValueError(f"package file schema_version mismatch: {rel.as_posix()}")

    return manifest


def _is_legacy_runtime_package_error(exc: ValueError) -> bool:
    return str(exc).startswith("runtime package missing required files:")


def build_manifest(
    *,
    source_dir: Path = DERIVED,
    bundle_class: str,
    package_id: str,
    package_kind: str,
    package_date: str,
    build_number: int,
    release_tag: str,
    story: StoryFreshness,
    source_commit: str | None = None,
    generated_at: str | None = None,
    allow_missing_required: bool = False,  # NEW
) -> dict:
    if bundle_class not in {"pages-runtime", "dev-derived"}:
        raise ValueError(f"unsupported bundle class: {bundle_class}")
    if not PACKAGE_ID_RE.match(package_id):
        raise ValueError(f"unsafe package id: {package_id}")

    source_dir = source_dir.resolve()
    generated_at = generated_at or _utc_now()
    source_commit = source_commit or _git_commit()
    source_epub = _source_epub_metadata(source_dir)
    _validate_source_epub_story(
        source_dir=source_dir,
        story=story,
        source_epub=source_epub,
    )
    curation_review = _curation_review_freshness(source_dir)

    if bundle_class == "pages-runtime":
        file_names = [
            *(f"{name}.json" for name in RUNTIME_REQUIRED),
            *(f"{name}.json" for name in RUNTIME_OPTIONAL if (source_dir / f"{name}.json").exists()),
        ]
    else:
        file_names = [path.name for path in _top_level_json_files(source_dir)]

    if allow_missing_required:  # NEW
        # Bootstrap pass: filter out required files that don't exist yet so _file_meta
        # doesn't fail on the dict comprehension below. The missing-required check after
        # the dict build will also be skipped (see further down).
        file_names = [name for name in file_names if (source_dir / name).exists()]

    files = {
        Path(name).stem: _file_meta(source_dir, source_dir / name)
        for name in file_names
    }
    missing_required = [
        name for name in RUNTIME_REQUIRED
        if name not in files and bundle_class == "pages-runtime"
    ]
    if missing_required and not allow_missing_required:  # MODIFIED
        raise FileNotFoundError(f"missing runtime data files: {', '.join(missing_required)}")

    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "package_id": package_id,
        "package_prefix": PACKAGE_PREFIX,
        "package_kind": package_kind,
        "package_date": package_date,
        "build_number": build_number,
        "generated_at": generated_at,
        "source_commit": source_commit,
        "release_tag": release_tag,
        "story_chapter_ordinal": story.chapter_ordinal,
        "story_chapter_num": story.chapter_num,
        "story_chapter_title": story.chapter_title,
        "version_label": _version_label(
            package_date=package_date,
            build_number=build_number,
            story=story,
        ),
        "version_description": _version_description(
            story=story,
            curation_review=curation_review,
        ),
        "contract": CONTRACT,
        "contract_version": CONTRACT_VERSION,
        "bundle_class": bundle_class,
        "entrypoints": {
            "web": {
                "required": RUNTIME_REQUIRED if bundle_class == "pages-runtime" else [],
                "optional": [
                    name for name in RUNTIME_OPTIONAL
                    if name in files and bundle_class == "pages-runtime"
                ],
            }
        },
        "files": files,
    }
    if curation_review is not None:
        manifest.update({
            "curation_reviewed_chapter_ordinal": curation_review.chapter_ordinal,
            "curation_reviewed_chapter_num": curation_review.chapter_num,
            "curation_reviewed_chapter_title": curation_review.chapter_title,
        })
    if source_epub:
        manifest["source_epub"] = source_epub
    return manifest


def write_current_runtime_manifest(
    *,
    source_dir: Path = DERIVED,
    package_date: str | None = None,
    build_number: int = 1,
    source_commit: str | None = None,
    generated_at: str | None = None,
    allow_missing_required: bool = False,  # NEW
) -> Path:
    package_date = package_date or _today()
    if allow_missing_required:
        # Bootstrap pass runs right after chapter_facts.json is written and
        # before visualization_facts.json is rebuilt, so any existing
        # visualization_facts.json may describe an older story position.
        story = _bootstrap_story_freshness(source_dir)
    else:
        story = _story_freshness(source_dir)
    release_tag = _release_tag(
        package_date=package_date,
        build_number=build_number,
        story=story,
    )
    package_id = _package_id(
        package_kind="runtime",
        package_date=package_date,
        build_number=build_number,
        story=story,
    )
    manifest = build_manifest(
        source_dir=source_dir,
        bundle_class="pages-runtime",
        package_id=package_id,
        package_kind="runtime",
        package_date=package_date,
        build_number=build_number,
        release_tag=release_tag,
        story=story,
        source_commit=source_commit or "phase1-committed-derived-data",
        generated_at=generated_at,
        allow_missing_required=allow_missing_required,  # NEW
    )
    out = source_dir / "data_package.json"
    _write_json(out, manifest)
    return out


def refresh_current_runtime_manifest(
    *,
    source_dir: Path = DERIVED,
    package_date: str | None = None,
    build_number: int | None = None,
    source_commit: str | None = None,
    generated_at: str | None = None,
    allow_missing_required: bool = False,
) -> Path:
    existing_path = source_dir / "data_package.json"
    existing = _read_json(existing_path) if existing_path.exists() else {}

    if build_number is None:
        existing_build = existing.get("build_number", 1)
        build_number = int(existing_build) if not isinstance(existing_build, int) else existing_build
    if package_date is None:
        existing_date = existing.get("package_date")
        package_date = existing_date if isinstance(existing_date, str) and existing_date else _today()
    if source_commit is None:
        existing_commit = existing.get("source_commit")
        source_commit = existing_commit if isinstance(existing_commit, str) and existing_commit else None

    return write_current_runtime_manifest(
        source_dir=source_dir,
        package_date=package_date,
        build_number=build_number,
        source_commit=source_commit,
        generated_at=generated_at,
        allow_missing_required=allow_missing_required,
    )


def check_local_derived_coherence(source_dir: Path = DERIVED) -> list[str]:
    """Return problems that make local ignored derived data unsafe to test."""
    problems: list[str] = []
    manifest_path = source_dir / "data_package.json"
    if not manifest_path.exists():
        problems.append("data/derived/data_package.json is missing")
        return problems
    try:
        manifest = _read_json(manifest_path)
    except Exception as exc:
        return [f"could not read data/derived/data_package.json: {exc}"]

    if manifest.get("bundle_class") != "pages-runtime":
        problems.append(
            "data/derived/data_package.json is not a pages-runtime manifest; "
            "run scripts/data_release.py manifest or download-dev again"
        )
    if manifest.get("package_kind") != "runtime":
        problems.append(
            "data/derived/data_package.json package_kind is not runtime; "
            "run scripts/data_release.py manifest or download-dev again"
        )
    for name, meta in (manifest.get("files") or {}).items():
        path = source_dir / str(meta.get("path", ""))
        if not path.exists():
            problems.append(f"manifest entry {name} points to missing {path.name}")
            continue
        digest = _sha256(path)
        if meta.get("sha256") != digest:
            problems.append(
                f"manifest entry {name} has stale sha256; "
                "run scripts/data_release.py manifest"
            )
    problems.extend(_check_predicted_rolls_fresh(source_dir))
    return problems


def _check_predicted_rolls_fresh(source_dir: Path) -> list[str]:
    required = [
        source_dir / "predicted_rolls.json",
        source_dir / "chapters.json",
        source_dir / "obtained_perks.json",
        source_dir / "chapter_sections.json",
        ROOT / "data" / "manual" / "section_classifications.json",
    ]
    if any(not path.exists() for path in required):
        return []

    scripts_dir = ROOT / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    try:
        from dataclasses import asdict
        from multi_grab import (
            load_overrides as load_multi_grab_overrides,
            merge_paid_units,
            unit_principal_cost,
            unit_total_cost,
        )
        import predict_rolls
        from regime_simulator import load_regime_transitions
    except Exception as exc:
        return [f"could not import roll prediction freshness check: {exc}"]

    original_paths = (
        predict_rolls.CHAPTERS_JSON,
        predict_rolls.OBTAINED_JSON,
        predict_rolls.SECTIONS_JSON,
        predict_rolls.OUT,
    )
    try:
        predict_rolls.CHAPTERS_JSON = source_dir / "chapters.json"
        predict_rolls.OBTAINED_JSON = source_dir / "obtained_perks.json"
        predict_rolls.SECTIONS_JSON = source_dir / "chapter_sections.json"
        predict_rolls.OUT = source_dir / "predicted_rolls.json"

        chapters = sorted(
            _read_json(source_dir / "chapters.json")["chapters"],
            key=lambda c: tuple(c["sort_key"]),
        )
        obtained = sorted(
            _read_json(source_dir / "obtained_perks.json")["perks"],
            key=lambda p: p.get("epub_sequence", 0),
        )
        units, _stats = merge_paid_units(obtained, load_multi_grab_overrides())
        paid_by_chapter: dict[str, list[dict]] = {}
        for unit in units:
            paid_by_chapter.setdefault(unit["chapter_num"], []).append({
                "cost": unit_total_cost(unit),
                "principal_cost": unit_principal_cost(unit),
            })
        if source_dir.resolve() != DERIVED.resolve():
            raise SystemExit(
                "predicted roll validation requires data/manual/"
                "section_classifications.json; non-default source_dir is not "
                "supported for this check"
            )
        cp_words_by_chapter = predict_rolls._load_cp_words_per_chapter()
        expected, _starts, _ends, total_words = predict_rolls._simulate(
            chapters,
            paid_by_chapter,
            cp_words_by_chapter,
            load_regime_transitions(),
        )
        cp_map = predict_rolls.build_map()
        slot_counter: dict[str, int] = {}
        for roll in expected:
            roll.epub_offset = predict_rolls.cp_to_epub(cp_map, roll.cp_offset)
            slot_counter[roll.chapter_num] = slot_counter.get(roll.chapter_num, 0) + 1
            roll.slot_index = slot_counter[roll.chapter_num]
        actual_doc = _read_json(source_dir / "predicted_rolls.json")
        actual = actual_doc.get("predicted")
        expected_dicts = [asdict(roll) for roll in expected]
    except Exception as exc:
        return [f"could not validate predicted_rolls.json freshness: {exc}"]
    finally:
        (
            predict_rolls.CHAPTERS_JSON,
            predict_rolls.OBTAINED_JSON,
            predict_rolls.SECTIONS_JSON,
            predict_rolls.OUT,
        ) = original_paths

    if actual != expected_dicts:
        return [
            "data/derived/predicted_rolls.json is stale relative to current "
            "chapters, obtained perks, chapter sections, and manual section "
            "classifications; run scripts/predict_rolls.py before deriving "
            "roll_facts/chapter_facts"
        ]
    if actual_doc.get("_total_cp_words") != total_words:
        return [
            "data/derived/predicted_rolls.json has a stale total word count; "
            "run scripts/predict_rolls.py"
        ]
    return []


def assert_local_derived_coherence(source_dir: Path = DERIVED) -> None:
    problems = check_local_derived_coherence(source_dir)
    if problems:
        details = "\n  - ".join(problems)
        raise RuntimeError(f"local derived data is stale or mixed:\n  - {details}")


def _copy_bundle_files(source_dir: Path, staging_dir: Path, manifest: dict) -> None:
    _write_json(staging_dir / "data_package.json", manifest)
    for meta in manifest["files"].values():
        src = source_dir / meta["path"]
        dst = staging_dir / meta["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _tar_directory(src_dir: Path, tar_path: Path) -> None:
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "w:gz") as tf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file():
                tf.add(path, arcname=path.relative_to(src_dir).as_posix())


def _write_checksums(paths: Iterable[Path], out_path: Path) -> None:
    lines = [f"{_sha256(path)}  {path.name}" for path in paths]
    out_path.write_text("\n".join(lines) + "\n")


def _clear_package_outputs(output_dir: Path) -> None:
    for pattern in (
        f"{PACKAGE_PREFIX}-runtime-*.tar.gz",
        f"{PACKAGE_PREFIX}-data-*.tar.gz",
        "SHA256SUMS",
    ):
        for path in output_dir.glob(pattern):
            if path.is_file():
                path.unlink()


def build_packages(
    *,
    source_dir: Path = DERIVED,
    output_dir: Path = DIST,
    package_date: str | None = None,
    build_number: int = 1,
    source_commit: str | None = None,
    generated_at: str | None = None,
) -> PackageOutputs:
    package_date = package_date or _today()
    generated_at = generated_at or _utc_now()
    source_commit = source_commit or _git_commit()
    source_dir = source_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    _clear_package_outputs(output_dir)

    story = _story_freshness(source_dir)
    release_tag = _release_tag(
        package_date=package_date,
        build_number=build_number,
        story=story,
    )
    runtime_id = _package_id(
        package_kind="runtime",
        package_date=package_date,
        build_number=build_number,
        story=story,
    )
    dev_id = _package_id(
        package_kind="data",
        package_date=package_date,
        build_number=build_number,
        story=story,
    )
    runtime_manifest = build_manifest(
        source_dir=source_dir,
        bundle_class="pages-runtime",
        package_id=runtime_id,
        package_kind="runtime",
        package_date=package_date,
        build_number=build_number,
        release_tag=release_tag,
        story=story,
        source_commit=source_commit,
        generated_at=generated_at,
    )
    dev_manifest = build_manifest(
        source_dir=source_dir,
        bundle_class="dev-derived",
        package_id=dev_id,
        package_kind="data",
        package_date=package_date,
        build_number=build_number,
        release_tag=release_tag,
        story=story,
        source_commit=source_commit,
        generated_at=generated_at,
    )

    runtime_tar = output_dir / f"{runtime_id}.tar.gz"
    dev_tar = output_dir / f"{dev_id}.tar.gz"
    checksums = output_dir / "SHA256SUMS"
    with tempfile.TemporaryDirectory(prefix="bcf-data-package-") as tmp:
        tmp_root = Path(tmp)
        runtime_stage = tmp_root / "runtime"
        dev_stage = tmp_root / "dev"
        _copy_bundle_files(source_dir, runtime_stage, runtime_manifest)
        _copy_bundle_files(source_dir, dev_stage, dev_manifest)
        _tar_directory(runtime_stage, runtime_tar)
        _tar_directory(dev_stage, dev_tar)
    _write_checksums([runtime_tar, dev_tar], checksums)
    return PackageOutputs(
        release_tag=release_tag,
        runtime_tar=runtime_tar,
        dev_tar=dev_tar,
        checksums_path=checksums,
    )


def build_release_tag(
    *,
    source_dir: Path = DERIVED,
    package_date: str | None = None,
    build_number: int = 1,
) -> str:
    package_date = package_date or _today()
    story = _story_freshness(source_dir.resolve())
    return _release_tag(
        package_date=package_date,
        build_number=build_number,
        story=story,
    )


def _safe_extract(tar_path: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"unsafe tar member type: {member.name}")
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"unsafe tar member path: {member.name}")
            target = (dest / member.name).resolve()
            if dest_resolved not in target.parents and target != dest_resolved:
                raise ValueError(f"unsafe tar member path: {member.name}")
        tf.extractall(dest, filter="data")


def prepare_pages(
    *,
    runtime_tars: list[Path],
    site_dir: Path,
    default_package_id: str | None = None,
    smoke_status_by_package_id: dict[str, str] | None = None,
    smoke_run_url: str | None = None,
    package_metadata_by_package_id: dict[str, dict] | None = None,
    max_site_mb: int = 900,
    skip_incompatible_runtime: bool = False,
) -> Path:
    if not runtime_tars:
        raise ValueError("at least one runtime tar is required")
    data_dir = site_dir / "data"
    packages_dir = data_dir / "packages"
    packages_dir.mkdir(parents=True, exist_ok=True)

    smoke_status_by_package_id = smoke_status_by_package_id or {}
    for package_id, status in smoke_status_by_package_id.items():
        if status not in SMOKE_STATUSES:
            raise ValueError(f"unsupported smoke_status for {package_id}: {status}")

    package_metadata_by_package_id = package_metadata_by_package_id or {}
    packages: list[dict] = []
    for tar_path in runtime_tars:
        with tempfile.TemporaryDirectory(prefix="bcf-pages-package-") as tmp:
            tmp_dir = Path(tmp)
            _safe_extract(tar_path, tmp_dir)
            try:
                manifest = validate_package_dir(tmp_dir, expected_bundle_class="pages-runtime")
            except ValueError as exc:
                if skip_incompatible_runtime and _is_legacy_runtime_package_error(exc):
                    print(f"skipping incompatible runtime package {tar_path}: {exc}", file=sys.stderr)
                    continue
                raise
            package_id = manifest["package_id"]
            package_dir = packages_dir / package_id
            if package_dir.exists():
                shutil.rmtree(package_dir)
            shutil.copytree(tmp_dir, package_dir)
            existing_metadata = package_metadata_by_package_id.get(package_id, {})
            smoke_status = smoke_status_by_package_id.get(
                package_id,
                existing_metadata.get("smoke_status", "unknown"),
            )
            if smoke_status not in SMOKE_STATUSES:
                raise ValueError(f"unsupported smoke_status for {package_id}: {smoke_status}")
            package_index_entry = {
                "package_id": package_id,
                "package_prefix": manifest.get("package_prefix"),
                "package_kind": manifest.get("package_kind"),
                "package_date": manifest.get("package_date"),
                "build_number": manifest.get("build_number"),
                "bundle_class": manifest["bundle_class"],
                "contract_version": manifest["contract_version"],
                "generated_at": manifest["generated_at"],
                "source_commit": manifest["source_commit"],
                "release_tag": manifest.get("release_tag"),
                "story_chapter_ordinal": manifest.get("story_chapter_ordinal"),
                "story_chapter_num": manifest.get("story_chapter_num"),
                "story_chapter_title": manifest.get("story_chapter_title"),
                "version_label": manifest.get("version_label", package_id),
                "version_description": manifest.get("version_description"),
                "curation_reviewed_chapter_ordinal": manifest.get(
                    "curation_reviewed_chapter_ordinal"
                ),
                "curation_reviewed_chapter_num": manifest.get(
                    "curation_reviewed_chapter_num"
                ),
                "curation_reviewed_chapter_title": manifest.get(
                    "curation_reviewed_chapter_title"
                ),
                "smoke_status": smoke_status,
                "path": f"data/packages/{package_id}",
            }
            if manifest.get("source_epub"):
                package_index_entry["source_epub"] = manifest["source_epub"]
            package_smoke_run_url = existing_metadata.get("smoke_run_url")
            if package_id in smoke_status_by_package_id and smoke_run_url:
                package_smoke_run_url = smoke_run_url
            if package_smoke_run_url:
                package_index_entry["smoke_run_url"] = package_smoke_run_url
            packages.append(package_index_entry)

    if not packages:
        raise ValueError("no compatible runtime packages were provided")

    if default_package_id and not (packages_dir / default_package_id).exists():
        if skip_incompatible_runtime:
            print(
                f"default package was not compatible and was skipped: {default_package_id}",
                file=sys.stderr,
            )
            default_package_id = None
        else:
            raise ValueError(f"default package was not provided: {default_package_id}")

    default_package_id = default_package_id or packages[0]["package_id"]
    default_package = packages_dir / default_package_id
    if not default_package.exists():
        raise ValueError(f"default package was not provided: {default_package_id}")

    for mirror in (data_dir / "default", data_dir / "derived"):
        if mirror.exists():
            shutil.rmtree(mirror)
        shutil.copytree(default_package, mirror)

    index = {
        "schema_version": 1,
        "default_package_id": default_package_id,
        "packages": packages,
    }
    out = data_dir / "packages.json"
    _write_json(out, index)

    size_bytes = sum(path.stat().st_size for path in site_dir.rglob("*") if path.is_file())
    max_bytes = max_site_mb * 1024 * 1024
    if size_bytes > max_bytes:
        raise RuntimeError(
            f"Pages artifact is {size_bytes / 1024 / 1024:.1f} MiB, "
            f"over the {max_site_mb} MiB budget"
        )
    return out


def publish_release(*, tag: str, assets: list[Path], title: str | None, draft: bool) -> None:
    cmd = ["gh", "release", "create", tag, *[str(path) for path in assets]]
    cmd.extend(["--title", title or tag])
    cmd.extend(["--notes", f"Versioned BCF derived data bundle {tag}."])
    if draft:
        cmd.append("--draft")
    subprocess.run(cmd, cwd=ROOT, check=True)


def download_dev_bundle(*, tag: str, asset: str, output_dir: Path = DERIVED) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bcf-dev-derived-") as tmp:
        tmp_dir = Path(tmp)
        subprocess.run(
            ["gh", "release", "download", tag, "--pattern", asset, "--dir", str(tmp_dir)],
            cwd=ROOT,
            check=True,
        )
        matches = list(tmp_dir.glob(asset))
        if not matches:
            raise FileNotFoundError(f"asset was not downloaded: {asset}")
        with tempfile.TemporaryDirectory(prefix="bcf-dev-derived-extract-") as extract_tmp:
            extract_dir = Path(extract_tmp)
            _safe_extract(matches[0], extract_dir)
            dev_manifest = validate_package_dir(
                extract_dir, expected_bundle_class="dev-derived"
            )
            for path in extract_dir.iterdir():
                if path.name == "data_package.json":
                    continue
                dest = output_dir / path.name
                if dest.exists():
                    if dest.is_dir():
                        shutil.rmtree(dest)
                    else:
                        dest.unlink()
                if path.is_dir():
                    shutil.copytree(path, dest)
                else:
                    shutil.copy2(path, dest)
            _write_json(output_dir / DEV_BUNDLE_MANIFEST_NAME, dev_manifest)
            write_current_runtime_manifest(
                source_dir=output_dir,
                package_date=str(dev_manifest["package_date"]),
                build_number=int(dev_manifest["build_number"]),
                source_commit=str(dev_manifest["source_commit"]),
                generated_at=str(dev_manifest["generated_at"]),
                allow_missing_required=True,
            )


def latest_dev_release_tag(*, limit: int = 50) -> str:
    raw = subprocess.check_output(
        [
            "gh",
            "release",
            "list",
            "--exclude-drafts",
            "--order",
            "desc",
            "--limit",
            str(limit),
            "--json",
            "tagName,isDraft",
        ],
        cwd=ROOT,
        text=True,
    )
    releases = json.loads(raw)
    for release in releases:
        tag = release.get("tagName") if isinstance(release, dict) else None
        if (
            isinstance(tag, str)
            and DATA_RELEASE_RE.match(tag)
            and not release.get("isDraft")
        ):
            return tag
    raise RuntimeError(f"no published {PACKAGE_PREFIX} data release found")


def resolve_dev_bundle_selection(tag: str | None, asset: str | None) -> tuple[str, str]:
    selected_tag = tag or latest_dev_release_tag()
    selected_asset = asset or f"{selected_tag}.tar.gz"
    return selected_tag, selected_asset


def _add_protected_tag(protected: dict[str, list[str]], tag: str | None, reason: str) -> None:
    if tag and DATA_RELEASE_RE.match(tag):
        protected.setdefault(tag, []).append(reason)


def _workflow_default_tags(paths: Iterable[Path]) -> dict[str, list[str]]:
    protected: dict[str, list[str]] = {}
    for path in paths:
        if not path.exists():
            continue
        for match in WORKFLOW_DEFAULT_TAG_RE.finditer(path.read_text()):
            _add_protected_tag(
                protected,
                match.group(1),
                f"workflow default in {path.relative_to(ROOT).as_posix()}",
            )
    return protected


def _packages_index_tags(index: dict, reason: str) -> dict[str, list[str]]:
    protected: dict[str, list[str]] = {}
    packages = index.get("packages")
    if not isinstance(packages, list):
        return protected
    default_package_id = index.get("default_package_id")
    for package in packages:
        if not isinstance(package, dict):
            continue
        tag = package.get("release_tag")
        package_id = package.get("package_id")
        package_reason = reason
        if package_id == default_package_id:
            package_reason = f"{reason} default package"
        _add_protected_tag(protected, tag, package_reason)
    return protected


def _deployed_packages_tags(url: str) -> dict[str, list[str]]:
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"WARNING: could not read deployed packages index {url}: {exc}")
        return {}
    return _packages_index_tags(payload, f"deployed Pages packages index {url}")


def _runtime_asset_for_package(package: dict) -> str:
    package_id = package.get("package_id")
    if not isinstance(package_id, str) or not PACKAGE_ID_RE.match(package_id):
        raise ValueError(f"unsafe package id: {package_id}")
    return f"{package_id}.tar.gz"


def download_pages_runtime_tars(
    *,
    packages_url: str,
    output_dir: Path,
    fallback_tag: str | None = None,
    fallback_asset: str | None = None,
    metadata_output: Path | None = None,
) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[Path] = []
    metadata: dict = {
        "packages_url": packages_url,
        "default_package_id": None,
        "packages": [],
    }
    try:
        with urllib.request.urlopen(packages_url, timeout=20) as response:
            index = json.loads(response.read().decode("utf-8"))
        packages = index.get("packages")
        if not isinstance(packages, list) or not packages:
            raise ValueError("deployed packages index has no packages")
        metadata["default_package_id"] = index.get("default_package_id")
        for package in packages:
            if not isinstance(package, dict):
                continue
            tag = package.get("release_tag")
            if not isinstance(tag, str) or not DATA_RELEASE_RE.match(tag):
                continue
            asset = _runtime_asset_for_package(package)
            subprocess.run(
                ["gh", "release", "download", tag, "--pattern", asset, "--dir", str(output_dir)],
                cwd=ROOT,
                check=True,
            )
            path = output_dir / asset
            if path.is_file():
                downloaded.append(path)
                metadata["packages"].append({
                    "package_id": package.get("package_id"),
                    "release_tag": tag,
                    "asset": asset,
                    "path": str(path),
                    "smoke_status": package.get("smoke_status", "unknown"),
                    "smoke_run_url": package.get("smoke_run_url"),
                })
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"WARNING: could not download deployed Pages runtime packages: {exc}")

    if not downloaded and fallback_tag and fallback_asset:
        subprocess.run(
            [
                "gh",
                "release",
                "download",
                fallback_tag,
                "--pattern",
                fallback_asset,
                "--dir",
                str(output_dir),
            ],
            cwd=ROOT,
            check=True,
        )
        path = output_dir / fallback_asset
        if path.is_file():
            downloaded.append(path)
            package_id = fallback_asset.removesuffix(".tar.gz")
            metadata["default_package_id"] = package_id
            metadata["packages"].append({
                "package_id": package_id,
                "release_tag": fallback_tag,
                "asset": fallback_asset,
                "path": str(path),
            })

    if metadata_output:
        _write_json(metadata_output, metadata)
    return downloaded


def _merge_protected(
    target: dict[str, list[str]],
    source: dict[str, list[str]],
) -> None:
    for tag, reasons in source.items():
        target.setdefault(tag, []).extend(reasons)


def cleanup_releases(
    *,
    keep_tags: set[str],
    limit: int,
    delete: bool,
    protect_workflow_defaults: bool = True,
    deployed_packages_url: str | None = DEFAULT_DEPLOYED_PACKAGES_URL,
) -> CleanupPlan:
    protected: dict[str, list[str]] = {}
    for tag in sorted(keep_tags):
        _add_protected_tag(protected, tag, "--keep-tag")
    if protect_workflow_defaults:
        _merge_protected(protected, _workflow_default_tags([
            ROOT / ".github" / "workflows" / "release.yml",
            ROOT / ".github" / "workflows" / "deploy-pages.yml",
            ROOT / ".github" / "workflows" / "data-release.yml",
        ]))
    if deployed_packages_url:
        _merge_protected(protected, _deployed_packages_tags(deployed_packages_url))

    raw = subprocess.check_output(
        ["gh", "release", "list", "--limit", str(limit), "--json", "tagName,isDraft,name"],
        cwd=ROOT,
        text=True,
    )
    releases = json.loads(raw)
    candidates: list[str] = []
    for rel in releases:
        tag = rel["tagName"]
        if not DATA_RELEASE_RE.match(tag):
            continue
        if tag in protected:
            reasons = "; ".join(protected[tag])
            print(f"protected {tag}: {reasons}")
            continue
        candidates.append(tag)

    for tag in candidates:
        if delete:
            subprocess.run(["gh", "release", "delete", tag, "--yes"], cwd=ROOT, check=True)
            print(f"deleted {tag}")
        else:
            print(f"would delete {tag}")
    return CleanupPlan(delete_candidates=candidates, protected_tags=protected)


def _path(value: str) -> Path:
    return Path(value).expanduser()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_manifest = sub.add_parser("manifest", help="write data/derived/data_package.json")
    p_manifest.add_argument("--source-dir", type=_path, default=DERIVED)
    p_manifest.add_argument("--date", default=None,
        help="Override package_date (YYYYMMDD). Default: read from existing manifest, else today.")
    p_manifest.add_argument("--build-number", type=int, default=None,
        help="Override build_number. Default: read from existing manifest, else 1.")
    p_manifest.add_argument("--source-commit", default=None)
    p_manifest.add_argument("--bootstrap", action="store_true",
        help="Pass 1 of the two-pass build: allow runtime-required files to be missing. Use before running build_visualization_facts.py on a clean tree.")

    p_package = sub.add_parser("package", help="build runtime and dev tar.gz bundles")
    p_package.add_argument("--source-dir", type=_path, default=DERIVED)
    p_package.add_argument("--output-dir", type=_path, default=DIST)
    p_package.add_argument("--date", default=_today())
    p_package.add_argument("--build-number", type=int, default=int(os.environ.get("GITHUB_RUN_NUMBER", "1")))
    p_package.add_argument("--source-commit")

    p_version = sub.add_parser("version-tag", help="print the release tag for current data")
    p_version.add_argument("--source-dir", type=_path, default=DERIVED)
    p_version.add_argument("--date", default=_today())
    p_version.add_argument("--build-number", type=int, default=int(os.environ.get("GITHUB_RUN_NUMBER", "1")))

    p_pages = sub.add_parser("prepare-pages", help="inject runtime bundles into a Pages artifact")
    p_pages.add_argument("--site-dir", type=_path, required=True)
    p_pages.add_argument("--runtime-tar", type=_path, action="append", required=True)
    p_pages.add_argument("--default-package-id")
    p_pages.add_argument(
        "--package-smoke-status",
        action="append",
        default=[],
        metavar="PACKAGE_ID=STATUS",
        help="smoke status for a runtime package in the Pages index",
    )
    p_pages.add_argument("--smoke-run-url")
    p_pages.add_argument(
        "--package-metadata-file",
        type=_path,
        help="existing packages metadata whose smoke status should be preserved",
    )
    p_pages.add_argument("--max-site-mb", type=int, default=900)
    p_pages.add_argument(
        "--skip-incompatible-runtime",
        action="store_true",
        help="skip older runtime tarballs that do not satisfy the current web data contract",
    )

    p_publish = sub.add_parser("publish", help="publish package assets as a GitHub Release")
    p_publish.add_argument("--tag", required=True)
    p_publish.add_argument("--asset", type=_path, action="append", required=True)
    p_publish.add_argument("--title")
    p_publish.add_argument("--draft", action="store_true")

    p_download = sub.add_parser("download-dev", help="download and unpack a dev-derived bundle")
    p_download.add_argument("--tag")
    p_download.add_argument("--asset")
    p_download.add_argument("--output-dir", type=_path, default=DERIVED)

    p_check = sub.add_parser("check-derived", help="check local data/derived coherence")
    p_check.add_argument("--source-dir", type=_path, default=DERIVED)

    p_download_pages = sub.add_parser(
        "download-pages-runtimes",
        help="download runtime tarballs referenced by the deployed Pages packages index",
    )
    p_download_pages.add_argument(
        "--packages-url",
        default=DEFAULT_DEPLOYED_PACKAGES_URL,
    )
    p_download_pages.add_argument("--output-dir", type=_path, required=True)
    p_download_pages.add_argument("--fallback-tag")
    p_download_pages.add_argument("--fallback-asset")
    p_download_pages.add_argument("--metadata-output", type=_path)

    p_cleanup = sub.add_parser("cleanup", help="dry-run or delete old data releases")
    p_cleanup.add_argument("--keep-tag", action="append", default=[])
    p_cleanup.add_argument("--limit", type=int, default=100)
    p_cleanup.add_argument(
        "--delete",
        action="store_true",
        help="actually delete unprotected candidate releases; omit for dry-run",
    )
    p_cleanup.add_argument(
        "--yes",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p_cleanup.add_argument(
        "--deployed-packages-url",
        default=DEFAULT_DEPLOYED_PACKAGES_URL,
        help="packages.json URL whose release tags must be protected",
    )
    p_cleanup.add_argument(
        "--no-protect-workflow-defaults",
        action="store_true",
        help="do not protect release tags referenced by workflow defaults",
    )
    p_cleanup.add_argument(
        "--no-protect-deployed-pages",
        action="store_true",
        help="do not protect release tags referenced by deployed packages.json",
    )

    args = parser.parse_args()
    if args.cmd == "manifest":
        out = refresh_current_runtime_manifest(
            source_dir=args.source_dir,
            package_date=args.date,
            build_number=args.build_number,
            source_commit=args.source_commit,
            allow_missing_required=args.bootstrap,
        )
        print(out.relative_to(ROOT))
    elif args.cmd == "package":
        outputs = build_packages(
            source_dir=args.source_dir,
            output_dir=args.output_dir,
            package_date=args.date,
            build_number=args.build_number,
            source_commit=args.source_commit,
        )
        print(outputs.runtime_tar)
        print(outputs.dev_tar)
        print(outputs.checksums_path)
    elif args.cmd == "version-tag":
        print(build_release_tag(
            source_dir=args.source_dir,
            package_date=args.date,
            build_number=args.build_number,
        ))
    elif args.cmd == "prepare-pages":
        smoke_status_by_package_id = {}
        for item in args.package_smoke_status:
            if "=" not in item:
                raise SystemExit(
                    "--package-smoke-status must be formatted as PACKAGE_ID=STATUS"
                )
            package_id, status = item.split("=", 1)
            smoke_status_by_package_id[package_id] = status
        package_metadata_by_package_id = {}
        if args.package_metadata_file:
            existing_index = _read_json(args.package_metadata_file)
            for package in existing_index.get("packages", []):
                if isinstance(package, dict) and package.get("package_id"):
                    package_metadata_by_package_id[package["package_id"]] = package
        out = prepare_pages(
            runtime_tars=args.runtime_tar,
            site_dir=args.site_dir,
            default_package_id=args.default_package_id,
            smoke_status_by_package_id=smoke_status_by_package_id,
            smoke_run_url=args.smoke_run_url,
            package_metadata_by_package_id=package_metadata_by_package_id,
            max_site_mb=args.max_site_mb,
            skip_incompatible_runtime=args.skip_incompatible_runtime,
        )
        print(out)
    elif args.cmd == "publish":
        publish_release(tag=args.tag, assets=args.asset, title=args.title, draft=args.draft)
    elif args.cmd == "download-dev":
        tag, asset = resolve_dev_bundle_selection(args.tag, args.asset)
        print(f"downloading {asset} from {tag}")
        download_dev_bundle(tag=tag, asset=asset, output_dir=args.output_dir)
    elif args.cmd == "check-derived":
        assert_local_derived_coherence(args.source_dir)
        print("local derived data ok")
    elif args.cmd == "download-pages-runtimes":
        paths = download_pages_runtime_tars(
            packages_url=args.packages_url,
            output_dir=args.output_dir,
            fallback_tag=args.fallback_tag,
            fallback_asset=args.fallback_asset,
            metadata_output=args.metadata_output,
        )
        for path in paths:
            print(path)
    elif args.cmd == "cleanup":
        cleanup_releases(
            keep_tags=set(args.keep_tag),
            limit=args.limit,
            delete=args.delete or args.yes,
            protect_workflow_defaults=not args.no_protect_workflow_defaults,
            deployed_packages_url=(
                None if args.no_protect_deployed_pages
                else args.deployed_packages_url
            ),
        )


if __name__ == "__main__":
    main()
