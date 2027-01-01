#!/usr/bin/env python3
"""Deterministic builder and dual-dev syncer for mc-viet-resourcepack."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.request
import zipfile

REPO_ROOT = Path(__file__).resolve().parent
PACK_DIR = REPO_ROOT / "pack"
MANIFEST_PATH = REPO_ROOT / "vendor" / "manifest.json"
OUTPUT_ZIP = REPO_ROOT / "server-pack.zip"
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
CHECKED_NAMESPACES = ("incendium", "dnt", "viet", "tooltrims")
# Text files are LF-normalised before zipping so a build on Windows (CRLF
# working tree) and a build on Linux/macOS produce the same SHA-1.
TEXT_SUFFIXES = (".json", ".mcmeta", ".txt", ".md", ".properties", ".lang")
# vi_vn values that are intentionally identical to en_us (proper names).
# Any other copied-English value fails the lang gate in verify_merged_pack.
LANG_SAME_ALLOWLIST = {
    ("incendium", "incendium"),
    ("incendium", "incendium.item.ghastling_egg.name"),
    ("incendium", "incendium.mob.quartz.ghastling.name"),
    ("dnt", "advancement.dnt.adventure.raid_pale_residence.title"),
    ("dnt", "⚠⚠⚠"),  # value is just the %s placeholder
    ("terralith", "biome.terralith.yellowstone"),
    ("tooltrims", "tooltrims.title"),
}
PLACEHOLDER_RE = re.compile(r"%(?:\d+\$)?[sdif]")


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_vendor_zip(vendor: dict, cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / vendor["filename"]
    expected = vendor["sha1"].lower()
    if target.exists():
        actual = sha1_file(target)
        if actual != expected:
            raise SystemExit(
                f"ERROR: cached {target} SHA-1 mismatch: expected {expected}, got {actual}"
            )
        return target

    tmp = target.with_suffix(target.suffix + ".tmp")
    req = urllib.request.Request(
        vendor["url"], headers={"User-Agent": "mc-viet-resourcepack-builder/1.0"}
    )
    print(f"Downloading {vendor['id']} -> {target} ...")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out)
        actual = sha1_file(tmp)
        if actual != expected:
            raise SystemExit(
                f"ERROR: downloaded {vendor['filename']} SHA-1 mismatch: "
                f"expected {expected}, got {actual}"
            )
        os.replace(tmp, target)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return target


def is_stripped(rel: str, manifest: dict) -> bool:
    for prefix in manifest["strip_prefixes"]:
        if rel.startswith(prefix):
            return True
    parts = rel.split("/")
    strip_segments = set(manifest["strip_segments"])
    if any(part in strip_segments for part in parts):
        return True
    if parts[-1] in set(manifest["strip_filenames"]):
        return True
    return False


def normalize_ref(ref: str) -> tuple[str, str]:
    if ":" in ref:
        ns, path = ref.split(":", 1)
        return ns, path
    return "minecraft", ref


def is_lang_path(rel: str) -> bool:
    parts = rel.split("/")
    return len(parts) == 4 and parts[0] == "assets" and parts[2] == "lang" and parts[3].endswith(".json")


def is_atlas_path(rel: str) -> bool:
    return rel.startswith("assets/minecraft/atlases/") and rel.endswith(".json")


def normalize_text_bytes(rel: str, data: bytes) -> bytes:
    if rel.lower().endswith(TEXT_SUFFIXES):
        return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return data


def load_pack_files() -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(PACK_DIR.rglob("*")):
        if path.is_file():
            rel = path.relative_to(PACK_DIR).as_posix()
            files[rel] = normalize_text_bytes(rel, path.read_bytes())
    return files


def extract_vendor_assets(vendor: dict, zip_path: Path, manifest: dict) -> tuple[dict[str, bytes], dict[str, int]]:
    stats = {"stripped_rules": 0, "legacy_mc_models_dropped": 0, "legacy_mc_models_kept": 0}
    layers: list[str] = vendor.get("layers", [""])
    extract_prefixes: list[str] | None = vendor.get("extract_prefixes")
    flattened: dict[str, bytes] = {}
    base_mc_item_models: set[str] = set()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for layer in layers:
            for info in zf.infolist():
                name = info.filename
                if name.endswith("/"):
                    continue
                if layer:
                    if not name.startswith(layer):
                        continue
                    rel = name[len(layer):]
                else:
                    if any(name.startswith(ov) for ov in layers if ov):
                        continue
                    if any(name.startswith(ov) for ov in vendor.get("skip_overlays", [])):
                        continue
                    rel = name

                if extract_prefixes is not None and not any(rel.startswith(p) for p in extract_prefixes):
                    continue
                if not rel.startswith("assets/"):
                    continue
                if is_stripped(rel, manifest):
                    stats["stripped_rules"] += 1
                    continue

                if layer and is_lang_path(rel):
                    # An overlay lang file would replace the base file whole;
                    # surface it instead of silently dropping base keys.
                    stats["overlay_lang_files"] = stats.get("overlay_lang_files", 0) + 1
                    print(f"WARNING: {vendor['id']} overlay {layer} contains lang file {rel}")
                flattened[rel] = normalize_text_bytes(rel, zf.read(info))
                if layer == "" and rel.startswith("assets/minecraft/models/item/") and rel.endswith(".json"):
                    base_mc_item_models.add(rel)

    if vendor.get("strip_legacy_mc_item_models"):
        referenced_helpers: set[str] = set()
        for rel, data in flattened.items():
            if rel.startswith("assets/incendium/models/") and rel.endswith(".json"):
                obj = json.loads(data.decode("utf-8"))
                parent = obj.get("parent")
                if isinstance(parent, str) and not parent.startswith("builtin/"):
                    ns, path = normalize_ref(parent)
                    if ns == "minecraft":
                        referenced_helpers.add(f"assets/minecraft/models/{path}.json")

        for rel in sorted(base_mc_item_models):
            obj = json.loads(flattened[rel].decode("utf-8"))
            is_legacy_override = isinstance(obj, dict) and "overrides" in obj
            if rel in referenced_helpers and not is_legacy_override:
                stats["legacy_mc_models_kept"] += 1
            else:
                flattened.pop(rel, None)
                stats["legacy_mc_models_dropped"] += 1

    return flattened, stats


def collect_cmd_thresholds(node: object, out: list[float]) -> None:
    if isinstance(node, dict):
        if (
            node.get("type") == "minecraft:range_dispatch"
            and node.get("property") == "minecraft:custom_model_data"
        ):
            for entry in node.get("entries", []):
                thresh = entry.get("threshold")
                if not isinstance(thresh, (int, float)) or isinstance(thresh, bool):
                    raise SystemExit(f"ERROR: non-numeric custom_model_data threshold: {thresh!r}")
                out.append(float(thresh))
        for value in node.values():
            collect_cmd_thresholds(value, out)
    elif isinstance(node, list):
        for item in node:
            collect_cmd_thresholds(item, out)


def dump_json_bytes(obj: object) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def merge_sparkles_item(rel: str, local_bytes: bytes, vendor_bytes: bytes, min_threshold: int) -> bytes:
    local_obj = json.loads(local_bytes.decode("utf-8"))
    vendor_obj = json.loads(vendor_bytes.decode("utf-8"))

    extra_top = set(vendor_obj) - {"model"}
    if extra_top:
        raise SystemExit(f"ERROR: {rel} vendor has unexpected top-level keys: {sorted(extra_top)}")

    vendor_model = vendor_obj.get("model")
    if not isinstance(vendor_model, dict):
        raise SystemExit(f"ERROR: {rel} vendor missing root 'model' object")
    expected_keys = {"type", "property", "entries", "fallback"}
    if set(vendor_model) != expected_keys:
        raise SystemExit(
            f"ERROR: {rel} vendor root model keys {sorted(vendor_model)} != {sorted(expected_keys)}"
        )
    if (
        vendor_model["type"] != "minecraft:range_dispatch"
        or vendor_model["property"] != "minecraft:custom_model_data"
    ):
        raise SystemExit(
            f"ERROR: {rel} vendor root model must be range_dispatch/custom_model_data, "
            f"got {vendor_model['type']}/{vendor_model['property']}"
        )

    entries = vendor_model["entries"]
    if not isinstance(entries, list) or not entries:
        raise SystemExit(f"ERROR: {rel} vendor has empty or invalid entries")

    for entry in entries:
        thresh = entry.get("threshold")
        if not isinstance(thresh, (int, float)) or isinstance(thresh, bool) or thresh < min_threshold:
            raise SystemExit(
                f"ERROR: {rel} vendor threshold {thresh!r} < required {min_threshold}"
            )

    local_thresholds: list[float] = []
    collect_cmd_thresholds(local_obj, local_thresholds)
    clashes = [t for t in local_thresholds if t >= min_threshold]
    if clashes:
        raise SystemExit(
            f"ERROR: {rel} local thresholds collide with vendor range >= {min_threshold}: {clashes}"
        )

    sorted_entries = sorted(copy.deepcopy(entries), key=lambda e: e["threshold"])
    merged_obj = copy.deepcopy(local_obj)
    merged_obj["model"] = {
        "type": "minecraft:range_dispatch",
        "property": "minecraft:custom_model_data",
        "entries": sorted_entries,
        "fallback": local_obj["model"],
    }
    return dump_json_bytes(merged_obj)


def merge_dnt_select_item(rel: str, local_bytes: bytes, vendor_bytes: bytes, rule: dict) -> bytes:
    local_obj = json.loads(local_bytes.decode("utf-8"))
    vendor_obj = json.loads(vendor_bytes.decode("utf-8"))

    extra_top = set(vendor_obj) - {"model"}
    if extra_top:
        raise SystemExit(f"ERROR: {rel} DnT vendor has unexpected top-level keys: {sorted(extra_top)}")

    vendor_model = vendor_obj.get("model")
    if not isinstance(vendor_model, dict):
        raise SystemExit(f"ERROR: {rel} DnT vendor missing root 'model' object")
    if (
        vendor_model.get("type") != "minecraft:select"
        or vendor_model.get("property") != rule["property"]
        or vendor_model.get("component") != rule["component"]
    ):
        raise SystemExit(f"ERROR: {rel} DnT vendor select schema mismatch: {vendor_model}")

    cases = vendor_model.get("cases")
    if not isinstance(cases, list) or not any(
        c.get("when") == rule["expected_when"] for c in cases
    ):
        raise SystemExit(
            f"ERROR: {rel} DnT vendor missing expected case {rule['expected_when']!r}"
        )

    local_model = local_obj.get("model")
    if (
        not isinstance(local_model, dict)
        or local_model.get("type") != "minecraft:range_dispatch"
        or local_model.get("property") != "minecraft:custom_model_data"
    ):
        raise SystemExit(f"ERROR: {rel} local model must be float range_dispatch/custom_model_data")

    merged_model = copy.deepcopy(vendor_model)
    merged_model["fallback"] = local_model
    merged_obj = copy.deepcopy(local_obj)
    merged_obj["model"] = merged_model
    return dump_json_bytes(merged_obj)


def parse_lang_dict(label: str, rel: str, data: bytes) -> dict[str, str]:
    obj = json.loads(data.decode("utf-8"))
    if not isinstance(obj, dict):
        raise SystemExit(f"ERROR: {label}:{rel} is not a JSON object")
    for k, v in obj.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise SystemExit(f"ERROR: {label}:{rel} has non-string entry {k!r}: {type(v).__name__}")
    return obj


def merge_atlas_sources(rel: str, base_bytes: bytes, vendor_bytes: bytes) -> tuple[bytes, int]:
    base_obj = json.loads(base_bytes.decode("utf-8"))
    vendor_obj = json.loads(vendor_bytes.decode("utf-8"))
    base_sources = base_obj.get("sources")
    vendor_sources = vendor_obj.get("sources")
    if not isinstance(base_sources, list) or not isinstance(vendor_sources, list):
        raise SystemExit(f"ERROR: {rel} atlas missing 'sources' list")
    seen = {json.dumps(src, sort_keys=True) for src in base_sources}
    added = 0
    for src in vendor_sources:
        key = json.dumps(src, sort_keys=True)
        if key not in seen:
            base_sources.append(src)
            seen.add(key)
            added += 1
    if added == 0:
        return base_bytes, 0
    return dump_json_bytes(base_obj), added


def collect_paletted_sprites(merged: dict[str, bytes]) -> set[str]:
    sprites: set[str] = set()
    for rel, data in merged.items():
        if not is_atlas_path(rel):
            continue
        obj = json.loads(data.decode("utf-8"))
        for src in obj.get("sources", []):
            if src.get("type") == "minecraft:paletted_permutations":
                perms = src.get("permutations", {})
                for tex in src.get("textures", []):
                    ns, path = normalize_ref(tex)
                    for perm in perms:
                        sprites.add(f"assets/{ns}/textures/{path}_{perm}.png")
    return sprites


def walk_item_model_refs(node: object, out: set[str]) -> None:
    if isinstance(node, dict):
        if "model" in node and isinstance(node["model"], str):
            out.add(node["model"])
        for value in node.values():
            walk_item_model_refs(value, out)
    elif isinstance(node, list):
        for item in node:
            walk_item_model_refs(item, out)


def verify_merged_pack(merged: dict[str, bytes], pack_files: dict[str, bytes], manifest: dict) -> dict[str, int]:
    # 1. Valid JSON everywhere.
    json_count = 0
    for rel, data in merged.items():
        if rel.endswith(".json"):
            json.loads(data.decode("utf-8"))
            json_count += 1

    # 2. No stripped/forbidden entries anywhere.
    forbidden: list[str] = []
    for rel in merged:
        if is_stripped(rel, manifest):
            forbidden.append(rel)
    if forbidden:
        raise SystemExit(f"ERROR: forbidden files leaked into output: {forbidden[:10]}")

    # 3. pack.mcmeta preserved untouched with expected MC 26.3 format.
    if merged.get("pack.mcmeta") != pack_files.get("pack.mcmeta"):
        raise SystemExit("ERROR: pack.mcmeta was altered from pack/pack.mcmeta")
    mcmeta = json.loads(merged["pack.mcmeta"].decode("utf-8"))
    pack_section = mcmeta.get("pack", {})
    expected_meta = manifest["pack_mcmeta_expected"]
    for key in ("min_format", "max_format"):
        if pack_section.get(key) != expected_meta[key]:
            raise SystemExit(
                f"ERROR: pack.mcmeta {key}={pack_section.get(key)!r} != {expected_meta[key]!r}"
            )

    # 4. Validate all referenced non-vanilla models & textures exist.
    paletted_sprites = collect_paletted_sprites(merged)
    missing_models: list[str] = []
    missing_textures: list[str] = []
    missing_mc_helpers: list[str] = []
    checked_ns = set(CHECKED_NAMESPACES)

    for rel, data in merged.items():
        if rel.startswith("assets/minecraft/items/") and rel.endswith(".json"):
            refs: set[str] = set()
            walk_item_model_refs(json.loads(data.decode("utf-8")), refs)
            for ref in sorted(refs):
                ns, path = normalize_ref(ref)
                if ns in checked_ns:
                    model_file = f"assets/{ns}/models/{path}.json"
                    if model_file not in merged:
                        missing_models.append(f"{rel} -> {ref} ({model_file})")

        parts = rel.split("/")
        if len(parts) >= 4 and parts[0] == "assets" and parts[1] in checked_ns and parts[2] == "models" and rel.endswith(".json"):
            obj = json.loads(data.decode("utf-8"))
            parent = obj.get("parent")
            if isinstance(parent, str) and not parent.startswith("builtin/"):
                ns, path = normalize_ref(parent)
                model_file = f"assets/{ns}/models/{path}.json"
                if ns in checked_ns:
                    if model_file not in merged:
                        missing_models.append(f"{rel} parent -> {parent} ({model_file})")
                elif ns == "minecraft" and parts[1] == "incendium":
                    # Custom underscore helpers (e.g. _shield) are non-vanilla.
                    leaf = path.split("/")[-1]
                    if leaf.startswith("_") and model_file not in merged:
                        missing_mc_helpers.append(f"{rel} parent -> {parent}")

            textures = obj.get("textures", {})
            if isinstance(textures, dict):
                for tex_val in textures.values():
                    if not isinstance(tex_val, str) or tex_val.startswith("#"):
                        continue
                    ns, path = normalize_ref(tex_val)
                    if ns in checked_ns:
                        tex_file = f"assets/{ns}/textures/{path}.png"
                        if tex_file not in merged and tex_file not in paletted_sprites:
                            missing_textures.append(f"{rel} tex -> {tex_val} ({tex_file})")

    if missing_models or missing_textures or missing_mc_helpers:
        lines = []
        for entry in missing_models[:20]:
            lines.append(f"  MISSING MODEL: {entry}")
        for entry in missing_textures[:20]:
            lines.append(f"  MISSING TEXTURE: {entry}")
        for entry in missing_mc_helpers[:20]:
            lines.append(f"  MISSING MC HELPER: {entry}")
        raise SystemExit(
            f"ERROR: broken asset references (models={len(missing_models)}, "
            f"textures={len(missing_textures)}, mc_helpers={len(missing_mc_helpers)}):\n"
            + "\n".join(lines)
        )

    # 5. Lang gate: every lang file must be a flat string dict (including
    # local-only files no vendor merged into), and for every namespace that
    # ships en_us, vi_vn must cover all en_us keys with matching placeholders
    # and no copied-English values outside the proper-name allowlist.
    lang_by_ns: dict[str, dict[str, dict[str, str]]] = {}
    for rel, data in sorted(merged.items()):
        if is_lang_path(rel):
            ns, locale = rel.split("/")[1], rel.split("/")[3][:-5]
            lang_by_ns.setdefault(ns, {})[locale] = parse_lang_dict("merged", rel, data)
    lang_stats: dict[str, dict[str, int]] = {}
    lang_errors: list[str] = []
    for ns, locales in sorted(lang_by_ns.items()):
        en = locales.get("en_us")
        vi = locales.get("vi_vn")
        if en is None:
            continue
        if vi is None:
            lang_errors.append(f"  {ns}: missing vi_vn.json completely ({len(en)} en_us keys)")
            continue
        missing = sorted(k for k in en if k not in vi)
        copied = sorted(
            k for k in en
            if vi.get(k) == en[k] and (ns, k) not in LANG_SAME_ALLOWLIST
        )
        empty = sorted(k for k, v in vi.items() if not v.strip())
        placeholder_bad = sorted(
            k for k in en
            if k in vi
            and sorted(PLACEHOLDER_RE.findall(en[k])) != sorted(PLACEHOLDER_RE.findall(vi[k]))
        )
        lang_stats[ns] = {
            "en": len(en), "vi": len(vi), "missing": len(missing),
            "copied_en": len(copied), "extra": len([k for k in vi if k not in en]),
        }
        for label, keys in (
            ("missing vi_vn", missing), ("copied English", copied),
            ("empty vi_vn", empty), ("placeholder mismatch", placeholder_bad),
        ):
            if keys:
                lang_errors.append(f"  {ns}: {label} x{len(keys)}: {keys[:10]}")
    if lang_errors:
        raise SystemExit("ERROR: lang gate failed:\n" + "\n".join(lang_errors))

    return {
        "json_files": json_count,
        "paletted_sprites": len(paletted_sprites),
        "lang_stats": lang_stats,
    }


def write_deterministic_zip(merged: dict[str, bytes], out_path: Path) -> None:
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in sorted(merged):
                zi = zipfile.ZipInfo(filename=rel, date_time=FIXED_ZIP_TIME)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.create_system = 3
                zi.external_attr = 0o100644 << 16
                zf.writestr(zi, merged[rel])

        with zipfile.ZipFile(tmp, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise SystemExit(f"ERROR: corrupt zip entry detected: {bad}")

        os.replace(tmp, out_path)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def sync_dev_packs(source_zip: Path, source_sha1: str) -> None:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise SystemExit("ERROR: APPDATA environment variable is not set; cannot run --sync-dev")
    targets = [
        Path(appdata) / ".minecraft" / "resourcepacks" / "Viet-Dev.zip",
        Path(appdata)
        / "ModrinthApp"
        / "profiles"
        / "Fabulously Optimized"
        / "resourcepacks"
        / "Viet-Dev.zip",
    ]
    for dst in targets:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        shutil.copyfile(source_zip, tmp)
        os.replace(tmp, dst)
        dst_sha1 = sha1_file(dst)
        if dst_sha1 != source_sha1:
            raise SystemExit(
                f"ERROR: synced {dst} SHA-1 mismatch: expected {source_sha1}, got {dst_sha1}"
            )
        print(f"Synced {dst} (sha1={dst_sha1})")


def build(sync_dev: bool) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cache_dir = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / manifest["cache_dir_name"]

    pack_files = load_pack_files()
    merged = dict(pack_files)
    origins: dict[str, str] = {rel: "pack" for rel in pack_files}
    lang_layers: dict[str, list[tuple[str, bytes]]] = {}
    for rel, data in pack_files.items():
        if is_lang_path(rel):
            lang_layers[rel] = []

    sparkles_cfg = manifest["merge_rules"]["sparkles_range_dispatch_items"]
    sparkles_paths = {
        f"assets/minecraft/items/{name}.json" for name in sparkles_cfg["items"]
    }
    dnt_cfg = manifest["merge_rules"]["dnt_select_items"]
    dnt_paths = {
        f"assets/minecraft/items/{name}.json": rule for name, rule in dnt_cfg["items"].items()
    }

    audit = {
        "pack_files": len(pack_files),
        "vendors": {},
        "sparkles_items_merged": [],
        "dnt_items_merged": [],
        "lang_files_merged": [],
        "atlas_sources_added": {},
    }

    for vendor in manifest["vendors"]:
        vid = vendor["id"]
        zip_path = ensure_vendor_zip(vendor, cache_dir)
        vendor_files, vstats = extract_vendor_assets(vendor, zip_path, manifest)
        added = 0
        for rel in sorted(vendor_files):
            data = vendor_files[rel]

            if vid == sparkles_cfg["vendor"] and rel in sparkles_paths:
                if rel not in pack_files:
                    raise SystemExit(f"ERROR: configured Sparkles collision missing from pack/: {rel}")
                merged[rel] = merge_sparkles_item(
                    rel, pack_files[rel], data, sparkles_cfg["min_vendor_threshold"]
                )
                origins[rel] = f"pack+{vid}"
                audit["sparkles_items_merged"].append(rel)
                continue

            if vid == dnt_cfg["vendor"] and rel in dnt_paths:
                if rel not in pack_files:
                    raise SystemExit(f"ERROR: configured DnT collision missing from pack/: {rel}")
                merged[rel] = merge_dnt_select_item(rel, pack_files[rel], data, dnt_paths[rel])
                origins[rel] = f"pack+{vid}"
                audit["dnt_items_merged"].append(rel)
                continue

            if is_lang_path(rel):
                lang_layers.setdefault(rel, []).append((vid, data))
                continue

            if is_atlas_path(rel) and rel in merged:
                new_bytes, num_added = merge_atlas_sources(rel, merged[rel], data)
                merged[rel] = new_bytes
                audit["atlas_sources_added"][rel] = audit["atlas_sources_added"].get(rel, 0) + num_added
                continue

            if rel in merged:
                raise SystemExit(
                    f"ERROR: unexpected file collision on {rel} "
                    f"(existing={origins[rel]}, incoming={vid})"
                )

            merged[rel] = data
            origins[rel] = vid
            added += 1

        vstats["files_added_direct"] = added
        audit["vendors"][vid] = vstats

    # Confirm every configured item rule actually matched a collision.
    missing_sp = sorted(sparkles_paths - set(audit["sparkles_items_merged"]))
    missing_dnt = sorted(set(dnt_paths) - set(audit["dnt_items_merged"]))
    if missing_sp or missing_dnt:
        raise SystemExit(
            f"ERROR: configured merge rule did not trigger: sparkles={missing_sp}, dnt={missing_dnt}"
        )

    # Merge all lang files: vendors in manifest order -> pack/ local-wins.
    for rel, v_entries in sorted(lang_layers.items()):
        if not v_entries:
            continue
        if len(v_entries) == 1 and rel not in pack_files:
            merged[rel] = v_entries[0][1]
            parse_lang_dict(v_entries[0][0], rel, v_entries[0][1])
            origins[rel] = v_entries[0][0]
            continue

        combined: dict[str, str] = {}
        sources: list[str] = []
        vendor_overrides = 0
        for vid, data in v_entries:
            vendor_dict = parse_lang_dict(vid, rel, data)
            vendor_overrides += sum(
                1 for k, v in vendor_dict.items() if k in combined and combined[k] != v
            )
            combined.update(vendor_dict)
            sources.append(vid)
        if vendor_overrides:
            print(f"WARNING: {rel}: {vendor_overrides} key(s) overridden vendor-over-vendor")
        if rel in pack_files:
            local_dict = parse_lang_dict("pack", rel, pack_files[rel])
            overridden = sum(1 for k, v in local_dict.items() if k in combined and combined[k] != v)
            combined.update(local_dict)
            sources.append("pack(local-wins)")
        else:
            overridden = 0
        merged[rel] = dump_json_bytes(combined)
        origins[rel] = "+".join(sources)
        audit["lang_files_merged"].append(
            {"path": rel, "sources": sources, "keys": len(combined), "local_overrides": overridden}
        )

    vinfo = verify_merged_pack(merged, pack_files, manifest)
    write_deterministic_zip(merged, OUTPUT_ZIP)
    size_bytes = OUTPUT_ZIP.stat().st_size
    zip_sha1 = sha1_file(OUTPUT_ZIP)

    print(f"Built {OUTPUT_ZIP}")
    print(f"  entries={len(merged)} json_validated={vinfo['json_files']} paletted_sprites={vinfo['paletted_sprites']}")
    print(f"  sparkles_items_merged={len(audit['sparkles_items_merged'])} dnt_items_merged={len(audit['dnt_items_merged'])} lang_merged={len(audit['lang_files_merged'])}")
    for vid, st in audit["vendors"].items():
        print(f"  vendor[{vid}]: {st}")
    for lm in audit["lang_files_merged"]:
        print(f"  lang: {lm['path']} keys={lm['keys']} local_overrides={lm['local_overrides']} sources={lm['sources']}")
    for ns, st in sorted(vinfo["lang_stats"].items()):
        print(
            f"  lang[{ns}]: en={st['en']} vi={st['vi']} missing={st['missing']} "
            f"copied_en={st['copied_en']} extra={st['extra']}"
        )
    print(f"  size={size_bytes} bytes")
    print(f"  sha1={zip_sha1}")

    if sync_dev:
        sync_dev_packs(OUTPUT_ZIP, zip_sha1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build deterministic server-pack.zip from pack/ + pinned vendors")
    parser.add_argument(
        "--sync-dev",
        action="store_true",
        help="Atomically copy server-pack.zip to both local Viet-Dev.zip resourcepacks folders and verify SHA-1",
    )
    args = parser.parse_args()
    build(sync_dev=args.sync_dev)
    return 0


if __name__ == "__main__":
    sys.exit(main())
