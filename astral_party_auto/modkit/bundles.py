"""读取游戏的 Unity 资源包（Addressable bundle）：列出资源、导出预览、建立索引。"""
from __future__ import annotations

import gc
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import UnityPy

from .dynamic import (
    classify_text_asset,
    extract_fairygui_dynamic_names,
    is_cri_usm_object,
    sequence_groups_from_names,
    text_asset_bytes,
)
from .unity_paths import local_low_dir, read_unity_identity, unity_catalog_roots_for_exe


# 资源包相对客户端 exe 所在目录的位置
AA_SUBPATH = ("StreamingAssets", "aa", "StandaloneWindows64")
UNITY_CACHE_DATA_FILE = "__data"

_TEXTURE_TYPES = {"Texture2D", "Sprite"}
# Unity 类型名 → 我们的选项卡
_TYPE_MAP = {
    "Texture2D": "texture",
    "Sprite": "texture",
    "TextAsset": "text",
    "Mesh": "mesh",
    "AnimationClip": "anim",
}

ASSET_TYPE_KEYS = ("texture", "text", "mesh", "anim", "dynamic")
# 子类型映射只用于快速判型，不新增浏览页一级分类。
_INDEX_KEYS = (*ASSET_TYPE_KEYS, "cri_usm")
INDEX_VERSION = 9

BundleDirectories = str | Path | Iterable[str | Path]


@dataclass(frozen=True)
class TextureInfo:
    name: str
    width: int
    height: int


@dataclass(frozen=True)
class BundleEntry:
    """逻辑包名与磁盘上的实际文件。

    旧版二者都是 ``xxx.bundle``；新版 Unity 缓存则是
    ``<缓存键>/<包哈希>/__data``，需要保留原包名供 Mod 匹配。
    """

    name: str
    path: Path


def hot_update_dir_for_exe(
    exe_path: str | Path,
    *,
    user_profile: str | Path | None = None,
) -> Path:
    """按 app.info 的公司/产品身份与系统 LocalLow 位置定位用户缓存。"""
    company, product = read_unity_identity(exe_path)
    return local_low_dir(user_profile=user_profile) / company / product / "com.unity.addressables" / "AssetBundles"


def _legacy_aa_dir_for_exe(exe_path: str | Path) -> Path:
    exe = Path(exe_path)
    data_dir = exe.parent / f"{exe.stem}_Data"
    return data_dir.joinpath(*AA_SUBPATH)


def _client_cache_dir_for_exe(exe_path: str | Path) -> Path:
    exe = Path(exe_path)
    return exe.parent / f"{exe.stem}_Data" / "com.unity.addressables" / "AssetBundles"


def bundle_dirs_for_exe(
    exe_path: str | Path,
    *,
    user_profile: str | Path | None = None,
) -> tuple[Path, ...]:
    """优先读取客户端数据目录缓存，再回退用户缓存与安装时的基础包。"""
    client_cache_dir = _client_cache_dir_for_exe(exe_path)
    try:
        hot_update_dir = hot_update_dir_for_exe(exe_path, user_profile=user_profile)
    except (OSError, ValueError):
        # 身份未知时仍可使用明确属于当前安装的资源；不能猜另一个产品的用户目录。
        hot_update_dir = None
    legacy_dir = _legacy_aa_dir_for_exe(exe_path)
    directories = tuple(
        directory
        for directory in _normalize_bundle_dirs((client_cache_dir, *((hot_update_dir,) if hot_update_dir else ()), legacy_dir))
        if directory.is_dir()
    )
    return directories or (legacy_dir,)


def aa_dir_for_exe(
    exe_path: str | Path,
    *,
    user_profile: str | Path | None = None,
) -> Path:
    """返回最高优先级资源目录；多目录读取请使用 ``bundle_dirs_for_exe``。"""
    return bundle_dirs_for_exe(exe_path, user_profile=user_profile)[0]


def read_bundle_textures(bundle_path: str | Path) -> list[TextureInfo]:
    """读出一个资源包里的所有贴图信息（名字 + 尺寸），不导出像素，尽量快。"""
    textures: list[TextureInfo] = []
    env = UnityPy.load(str(bundle_path))
    obj = data = None
    try:
        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            try:
                data = obj.read()
            except Exception:
                continue
            name = getattr(data, "m_Name", "") or getattr(data, "name", "") or "(未命名)"
            width = int(getattr(data, "m_Width", 0) or 0)
            height = int(getattr(data, "m_Height", 0) or 0)
            textures.append(TextureInfo(name=str(name), width=width, height=height))
        return textures
    finally:
        # UnityPy 的 Environment 与内部文件互相引用；主动断开局部引用并回收，
        # 否则 Windows 会暂时锁住用户选中的旧 bundle / 草稿 bundle。
        obj = data = None
        env = None
        gc.collect()


def read_bundle_asset_names(bundle_path: str | Path) -> dict[str, list[str]]:
    """一次扫包，按类型收集资源名。

    返回 texture/text/mesh/anim/dynamic → [name,...]，并额外返回：
    - sprite：Sprite 对象名字
    - atlas：被 Sprite 引用的 Texture2D 图集名（动画源图，不是动画帧）
    - sequence_frames：可用于序列帧组的非图集贴图/精灵图名字
    - cri_usm：CRI 影片对象（常见技能演出），不是 Unity AnimationClip

    - TextAsset 只收录可读文本到 text；FairyGUI（*_fui）等二进制不会混入 text。
    - dynamic 收集视频、Live2D/Spine/GIF/FairyGUI 等动态 2D 候选，以及序列帧组名。
    本游戏音效不在 Addressable bundle 的 AudioClip 里，故不索引音频。
    """
    from .maker import is_readable_text_asset

    out: dict[str, list[str]] = {k: [] for k in ASSET_TYPE_KEYS}
    texture_names: set[str] = set()
    sprite_names: set[str] = set()
    texture_path_names: dict[int, str] = {}
    sprite_texture_paths: set[int] = set()
    dynamic_seen: set[str] = set()
    cri_usm_names: list[str] = []
    bundle = Path(bundle_path)
    env = UnityPy.load(bundle.read_bytes(), path=str(bundle.parent))
    for obj in env.objects:
        tn = obj.type.name
        kind = _TYPE_MAP.get(tn)

        if tn == "MonoBehaviour":
            try:
                if is_cri_usm_object(obj):
                    name = str(obj.peek_name() or "")
                    if name and name not in cri_usm_names:
                        cri_usm_names.append(name)
                        if name not in dynamic_seen:
                            dynamic_seen.add(name)
                            out["dynamic"].append(name)
            except Exception:
                # 单个损坏的脚本对象不应使同包贴图与其它资源漏掉索引。
                pass
            continue

        # 视频 / 动画控制器不落在 _TYPE_MAP，单独收进 dynamic
        if tn in ("VideoClip", "VideoPlayer", "MovieTexture", "AnimatorController"):
            try:
                data = obj.read()
            except Exception:
                continue
            name = str(getattr(data, "m_Name", "") or getattr(data, "name", "") or "")
            if name and name not in dynamic_seen:
                dynamic_seen.add(name)
                out["dynamic"].append(name)
            continue

        if not kind:
            continue

        try:
            data = obj.read()
        except Exception:
            continue
        name = str(getattr(data, "m_Name", "") or getattr(data, "name", "") or "(未命名)")

        if kind == "texture":
            # Sprite 与 Texture2D 可能重名，贴图侧去重
            if name not in texture_names:
                texture_names.add(name)
                out["texture"].append(name)
            if tn == "Sprite":
                sprite_names.add(name)
                rd = getattr(data, "m_RD", None)
                tex = getattr(rd, "texture", None) if rd is not None else None
                if tex is not None:
                    pid = getattr(tex, "m_PathID", None)
                    if pid:
                        sprite_texture_paths.add(pid)
            elif tn == "Texture2D":
                texture_path_names[obj.path_id] = name
        elif kind == "text":
            raw = text_asset_bytes(data)
            dynamic_kind = classify_text_asset(name, raw)
            if dynamic_kind and name not in dynamic_seen:
                dynamic_seen.add(name)
                out["dynamic"].append(name)
            # FairyGUI 包内的动效/组件名也作为动态候选，方便找到卡牌、横幅等
            if dynamic_kind == "fairygui":
                for item in extract_fairygui_dynamic_names(raw):
                    full = f"{name}/{item}"
                    if full not in dynamic_seen:
                        dynamic_seen.add(full)
                        out["dynamic"].append(full)
            if is_readable_text_asset(data):
                out["text"].append(name)
        elif kind == "anim":
            out["anim"].append(name)
            if name not in dynamic_seen:
                dynamic_seen.add(name)
                out["dynamic"].append(name)
        else:
            out[kind].append(name)

    # 识别图集：被 Sprite 引用的 Texture2D 是动画源图，不是动画帧。
    atlas_names = {
        texture_path_names[pid]
        for pid in sprite_texture_paths
        if pid in texture_path_names
    }
    sequence_frame_names = [name for name in texture_names if name not in atlas_names]

    # 序列帧贴图：同包同名前缀 + 数字帧号成组，组名作为 dynamic 资源项。
    # 只用非图集贴图/精灵图组成动画帧，避免把 Cry-001 这类图集混进序列帧。
    for group in sequence_groups_from_names(sequence_frame_names):
        if group.base and group.base not in dynamic_seen:
            dynamic_seen.add(group.base)
            out["dynamic"].append(group.base)

    out["sprite"] = sorted(sprite_names)
    out["atlas"] = sorted(atlas_names)
    out["sequence_frames"] = sorted(sequence_frame_names)
    out["cri_usm"] = sorted(cri_usm_names)
    return out


def extract_texture_png(
    bundle_path: str | Path,
    out_png: str | Path,
    target_name: str | None = None,
) -> TextureInfo | None:
    """导出资源包里的贴图/精灵图为 PNG。target_name 为空时取第一张。"""
    env = UnityPy.load(str(bundle_path))
    obj = data = image = None
    try:
        for obj in env.objects:
            if obj.type.name not in ("Texture2D", "Sprite"):
                continue
            data = obj.read()
            name = str(getattr(data, "m_Name", "") or getattr(data, "name", "") or "(未命名)")
            if target_name and name != target_name:
                continue
            image = data.image
            if image is None:
                continue
            width = int(getattr(data, "m_Width", 0) or image.width)
            height = int(getattr(data, "m_Height", 0) or image.height)
            out = Path(out_png)
            out.parent.mkdir(parents=True, exist_ok=True)
            image.convert("RGBA").save(out)
            return TextureInfo(name=name, width=width, height=height)
        return None
    finally:
        obj = data = image = None
        env = None
        gc.collect()


def _latest_catalog_path(cache_root: Path) -> Path | None:
    # 新版可将资源文件缓存迁到客户端，但 catalog 仍留在用户目录。
    # 此处只查当前目录的相邻 catalog，由调用方按资源目录顺序继续回退。
    catalogs = []
    for path in cache_root.parent.glob("catalog_*.json"):
        try:
            if path.is_file():
                catalogs.append((path.stat().st_mtime_ns, path.name, path))
        except OSError:
            continue
    return max(catalogs)[2] if catalogs else None


def _active_catalog_bundle_names(cache_root: Path) -> set[str] | None:
    """读取当前 catalog 的包名；读取失败时返回 None，让调用方安全降级。"""
    catalog_path = _latest_catalog_path(cache_root)
    if catalog_path is None:
        return None
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    internal_ids = catalog.get("m_InternalIds") if isinstance(catalog, dict) else None
    if not isinstance(internal_ids, list):
        return None

    names: set[str] = set()
    for internal_id in internal_ids:
        value = str(internal_id).replace("\\", "/")
        name = value.rsplit("/", 1)[-1]
        if name.lower().endswith(".bundle"):
            names.add(name)
    return names


def _normalize_bundle_dirs(directories: BundleDirectories) -> tuple[Path, ...]:
    if isinstance(directories, (str, Path)):
        directories = (directories,)
    unique = []
    seen = set()
    for directory in directories:
        path = Path(directory)
        key = os.path.normcase(str(path.resolve()))
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return tuple(unique)


def _catalog_version_key(name: str) -> tuple[int, ...]:
    stem = Path(name).stem
    if stem.startswith("catalog_"):
        parts = stem[len("catalog_"):].split(".")
        if parts and all(part.isdigit() for part in parts):
            return tuple(int(part) for part in parts)
    return ()


def _active_names_for_dirs(directories: tuple[Path, ...]) -> set[str] | None:
    candidates = []
    for index, directory in enumerate(directories):
        catalog_path = _latest_catalog_path(directory)
        if catalog_path is None:
            continue
        candidates.append((_catalog_version_key(catalog_path.name), -index, directory))
    for _version, _neg_index, directory in sorted(candidates, reverse=True):
        active_names = _active_catalog_bundle_names(directory)
        if active_names is not None:
            return active_names
    return None


def _entries_from_dir(aa: Path, active_names: set[str] | None) -> dict[str, Path]:
    if not aa.is_dir():
        return {}

    paths_by_name: dict[str, Path] = {}
    for path in aa.glob("*.bundle"):
        if active_names is None or path.name in active_names:
            paths_by_name[path.name] = path

    cached_data_files = aa.glob(f"*/*/{UNITY_CACHE_DATA_FILE}")
    if cached_data_files:
        for data_file in cached_data_files:
            bundle_name = f"{data_file.parent.name}.bundle"
            if active_names is not None and bundle_name not in active_names:
                continue
            previous = paths_by_name.get(bundle_name)
            if previous is None:
                paths_by_name[bundle_name] = data_file
                continue
            try:
                if data_file.stat().st_mtime_ns > previous.stat().st_mtime_ns:
                    paths_by_name[bundle_name] = data_file
            except OSError:
                continue
    return paths_by_name


def iter_bundle_entries(aa_dirs: BundleDirectories) -> Iterable[BundleEntry]:
    """合并资源目录；同名包使用靠前目录中的版本，并按当前 catalog 过滤旧包。"""
    directories = _normalize_bundle_dirs(aa_dirs)
    active_names = _active_names_for_dirs(directories)
    paths_by_name: dict[str, Path] = {}
    for directory in directories:
        for bundle_name, path in _entries_from_dir(directory, active_names).items():
            paths_by_name.setdefault(bundle_name, path)

    return [BundleEntry(name, paths_by_name[name]) for name in sorted(paths_by_name)]


def bundle_file_map(aa_dirs: BundleDirectories) -> dict[str, Path]:
    return {entry.name: entry.path for entry in iter_bundle_entries(aa_dirs)}


def iter_bundle_files(aa_dirs: BundleDirectories) -> Iterable[Path]:
    """兼容旧调用：只返回磁盘实际路径。"""
    return [entry.path for entry in iter_bundle_entries(aa_dirs)]


def _bundle_inventory_key(entries: Iterable[BundleEntry]) -> str:
    entries = list(entries)
    entries_by_folder: dict[Path, list[BundleEntry]] = {}
    for entry in entries:
        entries_by_folder.setdefault(entry.path.parent, []).append(entry)
    file_stamps = {}
    for folder, siblings in entries_by_folder.items():
        if len(siblings) < 2:
            continue
        names = {entry.path.name for entry in siblings}
        try:
            # Windows 目录枚举带有普通文件的长度和时间，避免逐个查询数千个基础包。
            with os.scandir(folder) as files:
                for item in files:
                    if item.name not in names:
                        continue
                    try:
                        file_stamps[folder / item.name] = item.stat()
                    except OSError:
                        continue
        except OSError:
            continue
    inventory = hashlib.sha256()
    for entry in entries:
        try:
            stamp = file_stamps.get(entry.path) or entry.path.stat()
            details = (entry.name, str(entry.path), stamp.st_size, stamp.st_mtime_ns)
        except OSError:
            details = (entry.name, str(entry.path), "missing")
        inventory.update(json.dumps(details, ensure_ascii=False).encode("utf-8"))
        inventory.update(b"\n")
    return inventory.hexdigest()


def bundle_source_key(aa_dirs: BundleDirectories) -> str:
    """把官方版本标识与实际生效的资源文件信息一起用于索引失效。"""
    directories = _normalize_bundle_dirs(aa_dirs)
    parts = []
    for aa in directories:
        catalog_path = _latest_catalog_path(aa)
        if catalog_path is not None:
            hash_path = catalog_path.with_suffix(".hash")
            try:
                catalog_hash = hash_path.read_text(encoding="ascii").strip()
            except OSError:
                try:
                    catalog_hash = str(catalog_path.stat().st_mtime_ns)
                except OSError:
                    catalog_hash = "missing"
            try:
                with catalog_path.open("rb") as catalog_file:
                    content_hash = hashlib.file_digest(catalog_file, "sha256").hexdigest()
            except OSError:
                content_hash = "missing"
            parts.append(f"cache|{aa}|{catalog_path.name}|{catalog_hash}|{content_hash}")
            continue
        try:
            directory_stamp = aa.stat().st_mtime_ns
        except OSError:
            directory_stamp = 0
        parts.append(f"directory|{aa}|{directory_stamp}")
    parts.append(f"bundles|{_bundle_inventory_key(iter_bundle_entries(directories))}")
    return "||".join(parts)


def _empty_typed_index() -> dict[str, dict[str, list[str]]]:
    return {k: {} for k in _INDEX_KEYS}


def build_asset_index(
    aa_dirs: BundleDirectories,
    cache_path: str | Path,
    progress: Callable[[int, int, str], bool] | None = None,
) -> dict[str, dict[str, list[str]]]:
    """扫描所有资源包，建立多类型索引并缓存。

    返回 {texture|text|mesh|anim: {bundle文件名: [资源名...]}}
    progress(done, total, current) 返回 False 可中断。
    """
    bundles = list(iter_bundle_entries(aa_dirs))
    total = len(bundles)
    typed = _empty_typed_index()
    for done, bundle in enumerate(bundles, start=1):
        try:
            names_by_type = read_bundle_asset_names(bundle.path)
        except Exception:
            names_by_type = {k: [] for k in ASSET_TYPE_KEYS}
        for kind, names in names_by_type.items():
            if kind not in _INDEX_KEYS or not names:
                continue
            typed[kind][bundle.name] = names
        if progress is not None and not progress(done, total, bundle.name):
            break
    _save_typed_index(cache_path, typed, source=bundle_source_key(aa_dirs))
    return typed


def _save_typed_index(
    cache_path: str | Path,
    typed: dict[str, dict[str, list[str]]],
    *,
    source: str,
) -> None:
    cache = Path(cache_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": INDEX_VERSION,
        "source": source,
        **{k: typed.get(k, {}) for k in _INDEX_KEYS},
    }
    cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def load_asset_index(
    cache_path: str | Path,
    source_dir: BundleDirectories | None = None,
) -> dict[str, dict[str, list[str]]]:
    """加载当前资源版本的索引；旧布局索引会自动失效。"""
    cache = Path(cache_path)
    typed = _empty_typed_index()
    if not cache.exists():
        return typed
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return typed
    if not isinstance(data, dict):
        return typed
    if data.get("version") != INDEX_VERSION:
        return typed
    if source_dir is not None and data.get("source") != bundle_source_key(source_dir):
        return typed
    for kind in _INDEX_KEYS:
        block = data.get(kind)
        if isinstance(block, dict):
            typed[kind] = {
                str(bundle_name): [str(name) for name in names]
                for bundle_name, names in block.items()
                if isinstance(names, list)
            }
    return typed
