"""Use native FairyGUI MovieClips for verified card and standing-painting URLs."""
from __future__ import annotations

import hashlib
import math
from contextlib import ExitStack
from datetime import datetime
import copy
from pathlib import Path

import UnityPy
from PIL import Image

from .animation import _load_bundle, _preview, _read_replacement, _release_readers
from .bundles import bundle_source_key
from .dynamic import text_asset_bytes
from .emote_config import _objects
from .catalog_mods import atomic_bytes
from .emote_workspace import item_bundle_names
from .visual_catalog import VisualCatalogSource, find_visual_catalog_source

MAX_ATLAS_EDGE = 8192
MAX_ATLAS_BUNDLE_BYTES = 256 * 1024 * 1024
MAX_MOVIE_FRAMES = 120
_VISUAL_PREFIXES = ("UT_HandCard", "UT_Hero_Card", "UT_Hero_ThinCard", "UT_Hero_InGameCard",
                    "UT_Monster_Card", "UT_CardFront", "UT_IAltArt", "UT_AltArt_CardFront")


def animation_identity(texture_name: str) -> str:
    return "jm" + hashlib.sha256(texture_name.encode("utf-8")).hexdigest()[:16]


def _split_free(free: list[tuple], occupied: tuple) -> list[tuple]:
    ox, oy, ow, oh = occupied
    result = []
    for x, y, width, height in free:
        right, bottom = min(x + width, ox + ow), min(y + height, oy + oh)
        left, top = max(x, ox), max(y, oy)
        if right <= left or bottom <= top:
            result.append((x, y, width, height))
            continue
        if left > x:
            result.append((x, y, left - x, height))
        if right < x + width:
            result.append((right, y, x + width - right, height))
        if top > y:
            result.append((x, y, width, top - y))
        if bottom < y + height:
            result.append((x, bottom, width, y + height - bottom))
    return [rect for index, rect in enumerate(result) if not any(
        index != other and rect != candidate and rect[0] >= candidate[0] and rect[1] >= candidate[1]
        and rect[0] + rect[2] <= candidate[0] + candidate[2]
        and rect[1] + rect[3] <= candidate[1] + candidate[3]
        for other, candidate in enumerate(result))]


def _atlas_tiers(base_size: tuple[int, int], occupied: list[list[int]]) -> list[tuple[int, int]]:
    limit = MAX_ATLAS_EDGE
    min_w = max(base_size[0], *(x + w + 1 for x, _y, w, _h in occupied)) if occupied else base_size[0]
    min_h = max(base_size[1], *(y + h + 1 for _x, y, _w, h in occupied)) if occupied else base_size[1]
    candidates = [(4096, 4096), (8192, 4096), (4096, 8192), (8192, 8192)] if limit > 4096 else []
    tiers = [
        (w, h) for w, h in candidates
        if w <= limit and h <= limit and w >= min_w and h >= min_h
    ]
    if (limit, limit) not in tiers and limit >= min_w and limit >= min_h:
        tiers.append((limit, limit))
    return tiers


def _pack_into_size(atlas_size: tuple[int, int], base_size: tuple[int, int],
                    occupied: list[list[int]], frame_size: tuple[int, int], count: int) -> list[list[int]]:
    width, height = frame_size
    atlas_w, atlas_h = atlas_size
    if min(width, height, count) <= 0 or base_size[0] > atlas_w or base_size[1] > atlas_h:
        return []
    if width + 2 > atlas_w or height + 2 > atlas_h:
        return []
    free = _split_free([(0, 0, atlas_w, atlas_h)], (0, 0, *base_size))
    for x, y, w, h in occupied:
        free = _split_free(free, (max(0, x - 1), max(0, y - 1), w + 2, h + 2))
    placed = []
    for _ in range(count):
        fits = [rect for rect in free if rect[2] >= width + 2 and rect[3] >= height + 2]
        if not fits:
            break
        x, y, _, _ = min(fits, key=lambda rect: (min(rect[2] - width - 2, rect[3] - height - 2), rect[2] * rect[3], rect[1], rect[0]))
        placed.append([x + 1, y + 1, width, height])
        free = _split_free(free, (x, y, width + 2, height + 2))
    return placed


def _target_atlas_size(base_size: tuple[int, int], current_size: tuple[int, int],
                       occupied: list[list[int]], placements: list[list[int]]) -> tuple[int, int]:
    all_rects = [*occupied, *placements]
    need_w = max(base_size[0], current_size[0], *(x + w + 1 for x, _y, w, _h in all_rects)) if all_rects else max(base_size[0], current_size[0])
    need_h = max(base_size[1], current_size[1], *(y + h + 1 for _x, y, _w, h in all_rects)) if all_rects else max(base_size[1], current_size[1])
    for w, h in _atlas_tiers(base_size, all_rects):
        if w >= need_w and h >= need_h:
            return (w, h)
    return (MAX_ATLAS_EDGE, MAX_ATLAS_EDGE)


def pack_frames(base_size: tuple[int, int], occupied: list[list[int]], frame_size: tuple[int, int], count: int) -> list[list[int]]:
    """Reserve the entire original atlas; leave a pixel gutter around new frames.

    Prefers a compact 4096x4096 atlas while space allows, and expands up to
    MAX_ATLAS_EDGE (8192x8192) on demand when more animations are packed.
    """
    width, height = frame_size
    if min(width, height, count) <= 0 or max(*base_size, width, height) > MAX_ATLAS_EDGE:
        return []
    best: list[list[int]] = []
    for tier in _atlas_tiers(base_size, occupied):
        placed = _pack_into_size(tier, base_size, occupied, frame_size, count)
        if len(placed) == count:
            return placed
        if len(placed) > len(best):
            best = placed
    return best


def sample_frames(frames: list, durations: list, count: int) -> tuple[list, list[int]]:
    count = min(count, len(frames))
    if count < 2 or len(durations) != len(frames):
        raise ValueError("至少需要两帧动画。")
    indices = [index * len(frames) // count for index in range(count)]
    times = [max(1, round(sum(durations[start:end]))) for start, end in zip(indices, indices[1:] + [len(frames)])]
    if max(times) > 60000 or sum(times) > 30000:
        raise ValueError("动态素材最长支持 30 秒。")
    return [frames[index] for index in indices], times


def fit_animation_frames(base_size: tuple[int, int], occupied: list[list[int]],
                         source_size: tuple[int, int], count: int, *,
                         minimum_frames: int = 2) -> tuple[tuple[int, int], list[list[int]]]:
    """先保留原分辨率；大图无法容纳两帧时，等比缩小动画画布。"""
    width, height = source_size
    if min(width, height) <= 0:
        raise ValueError("卡面尺寸或动画帧数无效。")
    if count < 2:
        raise ValueError("至少需要两帧动画。")
    scale = min(1.0, (MAX_ATLAS_EDGE - 2) / max(width, height))
    previous = None
    while True:
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        if size == previous:
            break
        placements = pack_frames(base_size, occupied, size, min(count, MAX_MOVIE_FRAMES))
        if len(placements) >= minimum_frames:
            return size, placements
        previous = size
        scale *= 0.8
        if max(size) <= 16:
            break
    raise ValueError("当前图集已没有足够空间制作动画，请移除其它动态作品或新建作品集。")


def card_video_canvas(reference_size: tuple[int, int], frame_size: tuple[int, int]) -> tuple[tuple[int, int], list[int]]:
    """视频像素保持原样，透明留边只记录为 MovieClip 画布内的偏移。"""
    if any(type(value) is not int or value <= 0 for value in (*reference_size, *frame_size)):
        raise ValueError("卡面或视频帧尺寸无效。")
    reference_width, reference_height = reference_size
    width, height = frame_size
    if width * reference_height >= height * reference_width:
        canvas = (width, max(height, round(width * reference_height / reference_width)))
    else:
        canvas = (max(width, round(height * reference_width / reference_height)), height)
    if max(canvas) > MAX_ATLAS_EDGE:
        raise ValueError("视频与卡面的比例超出动画画布范围，请缩小视频帧后重试。")
    return canvas, [(canvas[0] - width) // 2, (canvas[1] - height) // 2, width, height]


def plan_card_video(base_size: tuple[int, int], occupied: list[list[int]],
                    source_size: tuple[int, int], duration_ms: float, *,
                    video_size: tuple[int, int] | None = None, display_aspect: float | None = None) -> dict:
    """按实际时长先规划图集画布和帧率，不解码完整尺寸的中间帧。"""
    from .emote_media import MAX_OUTPUT_PIXELS, MAX_VIDEO_FRAME_PIXELS
    if not math.isfinite(duration_ms) or duration_ms <= 0:
        raise ValueError("视频时长无效。")
    if any(type(value) is not int or value <= 0 for value in source_size):
        raise ValueError("卡面尺寸无效。")
    count = min(MAX_MOVIE_FRAMES, max(2, math.floor(duration_ms * 12 / 1000 + 0.5)))
    fps = min(60.0, count * 1000 / duration_ms)
    count = math.floor(duration_ms * fps / 1000 + 0.5)
    if count < 2:
        raise ValueError("视频太短，无法保留两帧动画，请延长素材后重试。")
    pixel_budget = min(MAX_VIDEO_FRAME_PIXELS, MAX_OUTPUT_PIXELS // count)
    width, height = source_size
    if video_size is not None:
        if any(type(value) is not int or value <= 0 for value in video_size):
            raise ValueError("源视频尺寸无效。")
        aspect = display_aspect if display_aspect is not None else video_size[0] / video_size[1]
        if not math.isfinite(aspect) or aspect <= 0:
            raise ValueError("源视频显示比例无效。")
        # 把 SAR 和旋转后的显示比例折进像素尺寸，保留源视频的像素预算。
        height = math.sqrt(video_size[0] * video_size[1] / aspect)
        width = height * aspect
        reference_aspect = source_size[0] / source_size[1]
        canvas_width_limit = min(MAX_ATLAS_EDGE, MAX_ATLAS_EDGE * reference_aspect)
        canvas_height_limit = min(MAX_ATLAS_EDGE, MAX_ATLAS_EDGE / reference_aspect)
        canvas_scale = min(canvas_width_limit / width, canvas_height_limit / height)
    else:
        canvas_scale = 1.0
    scale = min(1.0, canvas_scale, math.sqrt(pixel_budget / (width * height)))
    bounded_size = (max(1, math.floor(width * scale)), max(1, math.floor(height * scale)))
    size, _ = fit_animation_frames(base_size, occupied, bounded_size, count, minimum_frames=count)
    if size[0] * size[1] > MAX_VIDEO_FRAME_PIXELS or size[0] * size[1] * count > MAX_OUTPUT_PIXELS:
        raise ValueError("动画输出超过解码像素限制，请缩短视频或腾出图集空间。")
    return {"width": size[0], "height": size[1], "fps": fps}


def _frame_content_hash(frames: list[Image.Image], durations: list[int]) -> str:
    """内容身份包含每帧像素、尺寸与时序，文件改名不影响复用。"""
    if not frames or len(frames) != len(durations):
        raise ValueError("视频帧和时序不完整。")
    digest = hashlib.sha256(b"jixing-visual-video-v1\0")
    digest.update(len(frames).to_bytes(4, "little"))
    for frame, duration in zip(frames, durations):
        if type(duration) is not int or not 1 <= duration <= 60000:
            raise ValueError("视频帧时长无效。")
        for value in (*frame.size, duration):
            digest.update(value.to_bytes(4, "little"))
        with frame.convert("RGBA") as rgba:
            digest.update(rgba.tobytes())
    return digest.hexdigest()


def _owned_sprite_area(sprite: dict, base_size: tuple[int, int], atlas_size: tuple[int, int]) -> list[int]:
    x, y, width, height = sprite["rect"]
    if (sprite["atlas_id"] != "atlas0" or sprite["rotated"] or sprite["trimmed"]
            or min(x, y, width, height) < 1 or x + width >= atlas_size[0] or y + height >= atlas_size[1]):
        raise ValueError("动画帧或留边已被外部修改，已停止操作。")
    area = [x - 1, y - 1, width + 2, height + 2]
    if area[0] < base_size[0] and area[1] < base_size[1]:
        raise ValueError("动画帧或留边与原版界面重叠，已停止操作。")
    return area


def _clip_pixel_rects(package: dict, clip: dict, base_size: tuple[int, int], atlas_size: tuple[int, int]) -> list[list[int]]:
    from .fairygui_movieclip import _OWN_PATH

    if clip.get("path") != _OWN_PATH:
        raise ValueError("动画资源不属于当前工具生成的片段。")
    sprites = {row["id"]: row for row in package["sprites"]}
    rects = []
    for index, frame in enumerate(clip["frames"]):
        sprite_id = frame["sprite_id"]
        if sprite_id != f"{clip['id']}_{index}" or sprite_id not in sprites:
            raise ValueError("动画帧引用不属于当前工具片段。")
        sprite = sprites[sprite_id]
        _owned_sprite_area(sprite, base_size, atlas_size)
        x, y, width, height = frame["rect"]
        if (min(x, y) < 0 or x + width > clip["width"] or y + height > clip["height"]
                or frame["rect"][2:] != sprite["rect"][2:]):
            raise ValueError("动画画布与帧像素尺寸不一致。")
        rects.append(list(sprite["rect"]))
    return rects


def _find_shared_frames(package: dict, atlas: Image.Image, frames: list[Image.Image], durations: list[int],
                        base_size: tuple[int, int], draft_items: list[dict], content_hash: str) -> list[list[int]]:
    clips = {row["id"]: row for row in package["movieclips"]}
    for item in draft_items:
        if item.get("kind") != "visual_animation" or item.get("frame_content_sha256") not in (None, content_hash):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        clip = clips.get(animation_identity(name))
        if clip is None or [row["duration_ms"] for row in clip["frames"]] != durations:
            continue
        try:
            rects = _clip_pixel_rects(package, clip, base_size, atlas.size)
            # 保留全部候选区域，只执行与删除入口相同的共享几何检查。
            _clear_clip_pixels(atlas, package, clip, base_size, retained_rects=rects)
        except ValueError:
            continue
        if len(rects) != len(frames) or any(tuple(rect[2:]) != frame.size for rect, frame in zip(rects, frames)):
            continue
        matches = True
        for rect, frame in zip(rects, frames):
            x, y, width, height = rect
            with atlas.crop((x, y, x + width, y + height)) as pixels, frame.convert("RGBA") as rgba:
                if pixels.tobytes() != rgba.tobytes():
                    matches = False
                    break
        if matches:
            return rects
    return []


def _legacy_video_profiles(package: dict, atlas: Image.Image, draft_items: list[dict], video_info: dict,
                           durations: list[int], base_size: tuple[int, int], reference_size: tuple[int, int]) -> list[tuple[int, int]]:
    """旧草稿未记录内容摘要，只把现有尺寸作为候选，后续仍逐帧核对。"""
    from .emote_media import MAX_OUTPUT_PIXELS, MAX_VIDEO_FRAME_PIXELS

    clips = {row["id"]: row for row in package["movieclips"]}
    profiles = set()
    pixel_budget = min(MAX_VIDEO_FRAME_PIXELS, MAX_OUTPUT_PIXELS // len(durations))
    for item in draft_items:
        if (item.get("kind") != "visual_animation" or item.get("video_source_width") != video_info["source_width"]
                or item.get("video_source_height") != video_info["source_height"]):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        clip = clips.get(animation_identity(name))
        if clip is None or [row["duration_ms"] for row in clip["frames"]] != durations:
            continue
        try:
            rects = _clip_pixel_rects(package, clip, base_size, atlas.size)
            sizes = {tuple(rect[2:]) for rect in rects}
            if len(sizes) != 1:
                continue
            size = sizes.pop()
            if size[0] * size[1] > pixel_budget:
                continue
            card_video_canvas(reference_size, size)
        except ValueError:
            continue
        profiles.add(size)
    return sorted(profiles, key=lambda size: (size[0] * size[1], size), reverse=True)


def _clear_clip_pixels(atlas: Image.Image, package: dict, clip: dict, base_size: tuple[int, int], *,
                       retained_rects=()) -> None:
    """Check every owned rectangle before clearing its pixels and transparent border."""
    sprites = {row["id"]: row for row in package["sprites"]}
    owned = {frame["sprite_id"] for frame in clip["frames"]}
    from .fairygui_movieclip import _OWN_PATH

    other_owned = set()
    for other in package.get("movieclips", []):
        if other["id"] != clip.get("id") and other.get("path") == _OWN_PATH and other["id"].startswith("jm"):
            other_owned.update(frame["sprite_id"] for frame in other["frames"]
                               if frame["sprite_id"].startswith(other["id"] + "_"))
    protected = [row for row in package["sprites"] if row["id"] not in owned]
    retained = {tuple(rect) for rect in retained_rects}
    areas = []
    for sprite_id in owned:
        sprite = sprites[sprite_id]
        x, y, width, height = sprite["rect"]
        area = _owned_sprite_area(sprite, base_size, atlas.size)
        left, top, w, h = area
        shared = False
        for other in protected:
            px, py, pw, ph = other["rect"]
            if left < px + pw and left + w > px and top < py + ph and top + h > py:
                if (other["id"] in other_owned and other["atlas_id"] == sprite["atlas_id"]
                        and other["rect"] == sprite["rect"] and not other["rotated"] and not other["trimmed"]):
                    shared = True
                else:
                    raise ValueError("动画帧或留边与其它资源重叠，已停止操作。")
        if not shared and tuple(sprite["rect"]) not in retained and area not in areas:
            areas.append(area)
    for x, y, width, height in areas:
        atlas.paste((0, 0, 0, 0), (x, y, x + width, y + height))


def _object(env, kind: str, name: str):
    matches = [obj for obj in env.objects if obj.type.name == kind and obj.peek_name() == name]
    if len(matches) != 1:
        raise ValueError(f"资源名称不唯一或缺失：{name}")
    return matches[0]


@_release_readers
def _config_has_address(path: Path, tables: list[str], address: str) -> bool:
    """确认配置包每个目标表里都有这个精确地址；草稿配置可能早于当前游戏版本。"""
    from .visual_config import inspect_visual_config
    env = _load_bundle(path)
    for table in tables:
        report = inspect_visual_config(text_asset_bytes(_object(env, "TextAsset", table).read()), table)
        if not any(target["name"] == address for target in report["targets"]):
            return False
    return True


@_release_readers
def read_descriptor(path: Path) -> bytes:
    return text_asset_bytes(_object(_load_bundle(path), "TextAsset", "Common_fui").read())


@_release_readers
def read_atlas(path: Path) -> Image.Image:
    data = _object(_load_bundle(path), "Texture2D", "Common_atlas0").read()
    if data.m_MipCount != 1 or data.m_ImageCount != 1 or data.m_TextureDimension != 2:
        raise ValueError("公共图集的格式已变化，暂不进行动态制作。")
    if max(data.m_Width, data.m_Height) > MAX_ATLAS_EDGE:
        raise ValueError("公共图集超过支持尺寸。")
    return data.image.convert("RGBA")


@_release_readers
def write_descriptor(source: Path, output: Path, raw: bytes) -> None:
    env = _load_bundle(source)
    target = _object(env, "TextAsset", "Common_fui")
    before = _objects(env)
    key = (target.assets_file.name, target.path_id)
    data = target.read()
    data.m_Script = raw.decode("utf-8", errors="surrogateescape") if isinstance(data.m_Script, str) else raw
    data.save()
    payload = env.file.save(packer="lz4")
    restored = UnityPy.load(payload)
    after = _objects(restored)
    if before.keys() != after.keys() or any(before[k] != after[k] for k in before if k != key):
        raise ValueError("保存改变了公共界面的其它对象。")
    if text_asset_bytes(_object(restored, "TextAsset", "Common_fui").read()) != raw:
        raise ValueError("公共界面资源回读失败。")
    atomic_bytes(output, payload)


@_release_readers
def write_atlas(source: Path, output: Path, image: Image.Image) -> None:
    env = _load_bundle(source)
    target = _object(env, "Texture2D", "Common_atlas0")
    before = _objects(env)
    key = (target.assets_file.name, target.path_id)
    data = target.read()
    # RGBA32 keeps the decoded official pixels exact; never recompress them as BC7.
    data.set_image(image, target_format=4, mipmap_count=1)
    data.save()
    payload = env.file.save(packer="lz4")
    if len(payload) > MAX_ATLAS_BUNDLE_BYTES:
        raise ValueError(f"动态公共图集包超过 {MAX_ATLAS_BUNDLE_BYTES // (1024 * 1024)} MB。")
    restored = UnityPy.load(payload)
    after = _objects(restored)
    if before.keys() != after.keys() or any(before[k] != after[k] for k in before if k != key):
        raise ValueError("保存改变了图集中的其它对象。")
    saved = _object(restored, "Texture2D", "Common_atlas0").read().image.convert("RGBA")
    if saved.size != image.size or saved.tobytes() != image.tobytes():
        raise ValueError("图集像素回读失败。")
    atomic_bytes(output, payload)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class VisualAnimationWorkspace:
    def __init__(self, controller):
        self.controller = controller
        self._context = None
        self._source_key = None

    def _catalog_source(self) -> VisualCatalogSource:
        executable = getattr(self.controller, "game_executable", None)
        if not isinstance(executable, (str, Path)):
            executable = None
        return find_visual_catalog_source(self.controller.aa_dirs, executable)

    def _locations(self, source: VisualCatalogSource | None = None) -> dict:
        source = source or self._catalog_source()
        return source.read(self.controller.original_bundle_path).locations

    def _bundle_for(self, key: str, kind: str, locations: dict | None = None) -> str:
        expected = "UnityEngine.Texture2D" if key == "Common_atlas0" else "UnityEngine.TextAsset"
        if kind != expected:
            raise ValueError("卡面资源类型不匹配。")
        name = (locations if locations is not None else self._locations()).get(key)
        if name is None:
            raise ValueError(f"当前目录缺少资源地址：{key}")
        if self.controller.original_bundle_path(name) is None:
            raise ValueError(f"卡面所需资源尚未下载到本机：{key}。请先进入游戏加载相关界面，再刷新检测。")
        return name

    def _original_identity(self, names) -> tuple:
        """安装或还原 Mod 会改写游戏目录并切换到备份，缓存必须跟随实际原始文件。"""
        identity = []
        for name in sorted(names):
            path = self.controller.original_bundle_path(name)
            try:
                stat = path.stat() if path is not None else None
            except OSError:
                stat = None
            identity.append((name, str(path), stat.st_size if stat else None, stat.st_mtime_ns if stat else None))
        return tuple(identity)

    def context(self) -> dict:
        from .fairygui_movieclip import inspect_movieclip_package
        from .visual_config import inspect_visual_config
        self.controller._require_game()
        catalog_source = self._catalog_source()
        key = (bundle_source_key(self.controller.aa_dirs), catalog_source.fingerprint())
        if (self._source_key == key and self._context is not None
                and self._original_identity(self._context.get("originals", ())) == self._context.get("original_identity", ())):
            return self._context
        locations = self._locations(catalog_source)
        config_names = {locations[key] for key in ("GameData_CN", "GameData_INT") if key in locations}
        if len(config_names) != 1:
            raise ValueError("当前目录缺少唯一的卡面配置，请更新游戏资源后刷新检测。")
        config_name = next(iter(config_names))
        ui_name = self._bundle_for("Common_fui", "UnityEngine.TextAsset", locations)
        atlas_name = self._bundle_for("Common_atlas0", "UnityEngine.Texture2D", locations)
        original_identity = self._original_identity((config_name, ui_name, atlas_name))
        originals = {name: self.controller.original_bundle_path(name) for name in (config_name, ui_name, atlas_name)}
        if any(path is None for path in originals.values()):
            raise ValueError("缺少原始配置或公共界面资源。")
        raw = read_descriptor(originals[ui_name])
        package = inspect_movieclip_package(raw)
        if package["package_name"] != "Common" or len(package["atlases"]) != 1 or package["atlases"][0]["id"] != "atlas0":
            raise ValueError("当前公共界面布局尚未验证，暂不制作动态资源。")
        atlas = read_atlas(originals[atlas_name])
        if atlas.size != (package["atlases"][0]["width"], package["atlases"][0]["height"]):
            raise ValueError("公共图集与界面尺寸不一致。")
        env = _load_bundle(originals[config_name])
        tables = {name: inspect_visual_config(text_asset_bytes(_object(env, "TextAsset", name).read()), name) for name in ("Card", "Skin")}
        self._context = {"config_bundle": config_name, "ui_bundle": ui_name, "atlas_bundle": atlas_name,
                         "originals": originals, "original_identity": original_identity, "base_size": atlas.size, "package_id": package["package_id"], "tables": tables,
                         "catalog_source": {"path": str(catalog_source.path), "kind": catalog_source.kind}}
        self._source_key = key
        return self._context

    def selection(self, name: str) -> dict:
        recognized = isinstance(name, str) and name.startswith(_VISUAL_PREFIXES)
        try:
            context = self.context()
            targets = [(table, target) for table, info in context["tables"].items()
                       for target in info["targets"] if target["name"] == name]
            if not targets:
                return {"editable": False, "recognized": recognized,
                        "reason": "当前游戏配置没有引用这张卡面，可能是尚未加载的资源或旧版图片。请进入游戏加载对应卡牌后刷新检测与索引。"}
            draft = next((item for item in self.controller.draft_items if item.get("kind") == "visual_animation" and item.get("name") == name), None)
            return {"editable": True, "recognized": True, "experimental": True, "tables": [table for table, _ in targets],
                    "label": "动态卡面" if targets[0][0] == "Card" else "动态立绘", "draft": bool(draft),
                    "reason": "使用游戏原生逐帧播放，保留玩法与拥有状态。共享同一图片的界面会一起改变；游戏内效果需实测。"}
        except (OSError, ValueError, KeyError) as exc:
            return {"editable": False, "recognized": recognized, "reason": str(exc)}

    def _selection(self) -> tuple[dict, dict]:
        selection = self.controller.selection or {}
        if selection.get("asset_type") != "texture":
            raise ValueError("请先选择一张卡面或立绘图片。")
        support = self.selection(selection.get("name", ""))
        if not support.get("editable"):
            raise ValueError(support["reason"])
        return selection, support

    def _source(self, name: str, context: dict) -> Path:
        draft = self.controller._draft_dir() / name
        return draft if draft.is_file() else context["originals"][name]

    def _current_config(self, context: dict, folder: Path) -> Path:
        """作品集配置早于当前游戏版本时先重建，避免把旧版 GameData 带进新作品或安装。"""
        from .draft_config import current_draft_config
        config_name = context["config_bundle"]
        try:
            return current_draft_config(self.controller.draft_items, config_name, self.controller._draft_dir() / config_name,
                                        context["originals"][config_name], folder, self.controller.log)
        except (OSError, ValueError, KeyError) as exc:
            raise ValueError(f"作品集里的游戏配置早于当前游戏版本，按当前版本自动重建失败：{exc}。请另建作品集后再制作。") from exc

    def _config_base(self, context: dict, tables: list[str], addresses: list[str], folder: Path) -> tuple[Path, str]:
        """返回实际含有目标地址的配置来源和地址；草稿配置过时（如游戏更新新增卡牌）时按当前版本重建。"""
        from .draft_config import rebuild_draft_config, replayable
        config_name = context["config_bundle"]
        original = context["originals"][config_name]
        source = self._current_config(context, folder)
        for address in addresses:
            if _config_has_address(source, tables, address):
                return source, address
        if source == original:
            raise ValueError("游戏原始配置里找不到这张卡面，可能是刚安装、暂停或还原过 Mod，或游戏资源刚更新。"
                             "请在首页刷新检测后重新选择这张图片；仍失败时请导出诊断报告反馈。")
        try:
            if not replayable(self.controller.draft_items, config_name):
                raise ValueError("作品集中还有其它修改游戏配置的作品，无法自动合并")
            rebuilt = rebuild_draft_config(self.controller.draft_items, config_name, original, folder)
            address = next((address for address in addresses if _config_has_address(rebuilt, tables, address)), None)
            if address is None:
                raise ValueError("重建后的配置仍找不到这张卡面")
        except (OSError, ValueError, KeyError) as exc:
            raise ValueError("作品集里保存的游戏配置来自旧版本游戏或已被改动，缺少这张卡面；"
                             f"按当前游戏版本自动重建失败：{exc}。请另建作品集后再制作。") from exc
        self.controller.log("作品集中的游戏配置与当前游戏版本不一致，已按当前版本重建并保留已有的表情和动态作品。")
        return rebuilt, address

    def preview(self, name: str, descriptor: Path, atlas_path: Path) -> dict:
        from .fairygui_movieclip import inspect_movieclip_package
        package = inspect_movieclip_package(read_descriptor(descriptor))
        clip = next((row for row in package["movieclips"] if row["id"] == animation_identity(name)), None)
        if clip is None:
            raise ValueError("作品集里没有此动态资源。")
        sprites = {row["id"]: row for row in package["sprites"]}
        atlas = read_atlas(atlas_path)
        def frames():
            for frame in clip["frames"]:
                sprite = sprites[frame["sprite_id"]]
                x, y, width, height = sprite["rect"]
                pixels = atlas.crop((x, y, x + width, y + height))
                canvas = Image.new("RGBA", (clip["width"], clip["height"]))
                canvas.paste(pixels, tuple(frame["rect"][:2]))
                yield canvas
        content_width, content_height = clip["frames"][0]["rect"][2:]
        return _preview(frames(), [f"第 {index + 1} 帧" for index in range(len(clip["frames"]))],
                        [frame["duration_ms"] for frame in clip["frames"]], len(clip["frames"]),
                        info={"animation_kind": "native_movieclip", "content_width": content_width,
                              "content_height": content_height,
                              "notice": f"实际帧像素 {content_width} × {content_height}。从生成的界面包和图集回读，游戏内效果仍需实测。"})

    def draft_preview(self) -> dict:
        selection, _ = self._selection()
        context = self.context()
        return self.preview(selection["name"], self._source(context["ui_bundle"], context), self._source(context["atlas_bundle"], context))

    def prepare(self, source: Path, folder: Path) -> dict:
        from .emote_media import detect_emote_media, adapt_video_source, _fit_frame
        from .fairygui_movieclip import inspect_movieclip_package, append_movieclip, remove_movieclip
        from .visual_config import replace_visual_config_bundle
        selection, support = self._selection()
        context = self.context()
        shared_bundles = {context["ui_bundle"], context["atlas_bundle"]}
        if any(item.get("kind") != "visual_animation" and item_bundle_names(item) & shared_bundles for item in self.controller.draft_items):
            raise ValueError("此作品集已经编辑了公共界面或图集，请另建一套动态作品，避免两类编辑互相覆盖。")
        item_id = animation_identity(selection["name"])
        sources = {name: self._source(name, context) for name in context["originals"]}
        selected_source = self.controller.original_bundle_path(selection["bundle"])
        if selected_source is None:
            raise ValueError("原图片资源缺失。")
        fingerprints = {str(path): _digest(path) for path in [source, selected_source, *sources.values(), *context["originals"].values()]}
        draft_items = copy.deepcopy(self.controller.draft_items)
        raw = read_descriptor(sources[context["ui_bundle"]])
        package = inspect_movieclip_package(raw)
        existing_package = package
        existing = next((row for row in package["movieclips"] if row["id"] == item_id), None)
        if existing:
            raw = remove_movieclip(raw, item_id=item_id)
            package = inspect_movieclip_package(raw)
        source_size = (selection["width"], selection["height"])
        occupied = [list(rect) for rect in dict.fromkeys(tuple(row["rect"]) for row in package["sprites"] if row["id"].startswith("jm"))]
        with ExitStack() as images:
            decoded_size = source_size
            video_info = None
            kind = detect_emote_media(source)
            if kind == "video":
                frames, video_info = adapt_video_source(
                    source, {"width": source_size[0], "height": source_size[1], "fps": 12}, work_dir=folder,
                    source_planner=lambda info: plan_card_video(
                        context["base_size"], [], source_size, info["duration_ms"],
                        video_size=(info["width"], info["height"]), display_aspect=info["display_aspect"]))
                decoded_size = (video_info["width"], video_info["height"])
                total_ms = round(video_info["source_duration_ms"])
                durations = [round((index + 1) * total_ms / len(frames)) - round(index * total_ms / len(frames))
                             for index in range(len(frames))]
            elif kind == "usm":
                raise ValueError("卡面和立绘目前使用逐帧图片，请导入 GIF、APNG、WebP 或普通视频。")
            else:
                frames, durations, _ = _read_replacement(source)
            for frame in frames:
                images.callback(frame.close)
            original_count = len(frames)
            current_atlas = images.enter_context(read_atlas(sources[context["atlas_bundle"]]))
            content_hash = None
            reused_frames = False
            if video_info is not None:
                size = decoded_size
                content_hash = _frame_content_hash(frames, durations)
                placements = _find_shared_frames(existing_package, current_atlas, frames, durations,
                                                  context["base_size"], draft_items, content_hash)
                reused_frames = bool(placements)
                if not placements:
                    placements = pack_frames(context["base_size"], occupied, size, len(frames))
                if len(placements) != len(frames):
                    profiles = _legacy_video_profiles(existing_package, current_atlas, draft_items, video_info,
                                                       durations, context["base_size"], source_size)
                    for frame in frames:
                        frame.close()
                    for profile in profiles:
                        if profile == size:
                            continue
                        possible_frames, possible_info = adapt_video_source(
                            source, {"width": profile[0], "height": profile[1], "fps": video_info["fps"]}, work_dir=folder,
                            source_planner=lambda info, profile=profile: {
                                "width": profile[0], "height": profile[1], "fps": original_count * 1000 / info["duration_ms"],
                            })
                        for frame in possible_frames:
                            images.callback(frame.close)
                        possible_hash = _frame_content_hash(possible_frames, durations)
                        shared = _find_shared_frames(existing_package, current_atlas, possible_frames, durations,
                                                      context["base_size"], draft_items, possible_hash)
                        if shared:
                            frames, video_info, size = possible_frames, possible_info, profile
                            content_hash, placements, reused_frames = possible_hash, shared, True
                            break
                        for frame in possible_frames:
                            frame.close()
                    if not reused_frames:
                        raise ValueError(f"图集空间不足，无法保存 {size[0]} × {size[1]} 像素的 {original_count} 帧视频。请移除其它动态作品或另建作品集。")
            else:
                size, placements = fit_animation_frames(context["base_size"], occupied, decoded_size, len(frames))
            canvas_size, frame_rect = card_video_canvas(source_size, size) if video_info is not None else (size, [0, 0, *size])
            frames, durations = sample_frames(frames, durations, len(placements))
            placements = placements[:len(frames)]
            target_atlas_size = _target_atlas_size(context["base_size"], current_atlas.size, occupied, placements)
            atlas = images.enter_context(Image.new("RGBA", target_atlas_size))
            atlas.paste(current_atlas, (0, 0))
            before_original = current_atlas.crop((0, 0, *context["base_size"])).tobytes()
            if existing:
                _clear_clip_pixels(atlas, existing_package, existing, context["base_size"],
                                   retained_rects=placements if reused_frames else ())
            records = []
            for frame, duration, rect in zip(frames, durations, placements):
                if not reused_frames:
                    with _fit_frame(frame, *size) as fitted:
                        atlas.paste(fitted, tuple(rect[:2]))
                records.append({"rect": frame_rect, "atlas_rect": rect, "duration_ms": duration})
            if atlas.crop((0, 0, *context["base_size"])).tobytes() != before_original:
                raise ValueError("动态帧覆盖了原版界面像素，未保存。")
            raw = append_movieclip(raw, item_id=item_id, atlas_id="atlas0", width=canvas_size[0], height=canvas_size[1],
                                   frames=records, atlas_width=target_atlas_size[0], atlas_height=target_atlas_size[1])
            ui_output = folder / context["ui_bundle"]
            atlas_output = folder / context["atlas_bundle"]
            write_descriptor(sources[context["ui_bundle"]], ui_output, raw)
            write_atlas(sources[context["atlas_bundle"]], atlas_output, atlas)
            url = "ui://" + context["package_id"] + item_id
            config_output = folder / context["config_bundle"]
            old_item = next((item for item in self.controller.draft_items if item.get("kind") == "visual_animation" and item.get("name") == selection["name"]), None)
            addresses = [old_item["movieclip_url"], selection["name"]] if old_item else [selection["name"]]
            config_source, old_address = self._config_base(context, support["tables"], addresses, folder)
            for index, table in enumerate(support["tables"]):
                destination = config_output if index == len(support["tables"]) - 1 else folder / f"config-{index}.bundle"
                replace_visual_config_bundle(config_source, destination, table, old_address, url)
                config_source = destination
            item = {"kind": "visual_animation", "bundle": context["config_bundle"], "name": selection["name"],
                    "source_bundle": selection["bundle"], "extra_bundles": [context["ui_bundle"], context["atlas_bundle"]],
                    "tables": support["tables"], "movieclip_url": url, "frame_count": len(frames), "duration_ms": sum(durations),
                    "width": canvas_size[0], "height": canvas_size[1], "source_width": source_size[0], "source_height": source_size[1],
                    "content_width": size[0], "content_height": size[1],
                    "note": source.name, "at": datetime.now().isoformat(timespec="seconds")}
            if any(_digest(Path(path)) != digest for path, digest in fingerprints.items()):
                raise ValueError("素材或草稿在制作过程中改变，请重新导入。")
            preview = self.preview(selection["name"], ui_output, atlas_output)
            notice = f"输出 {len(frames)} 帧 · {sum(durations) / 1000:.2f} 秒 · 画布 {canvas_size[0]} × {canvas_size[1]}，实际帧像素 {size[0]} × {size[1]}。"
            if len(frames) < original_count:
                notice += "已按图集剩余空间抽帧。"
            if video_info is not None:
                item.update(video_source_width=video_info["source_width"], video_source_height=video_info["source_height"],
                            frame_content_sha256=content_hash)
                notice += f"源视频 {video_info['source_width']} × {video_info['source_height']}，按实际时长采样为 {video_info['fps']:.2f} 帧/秒，忽略音轨。"
                if reused_frames:
                    notice += "已复用作品集中的相同视频帧。"
            elif size != source_size:
                notice += f"原卡面 {source_size[0]} × {source_size[1]}，动画已等比缩小，由游戏按显示框缩放。"
            return {"item": item, "staged": {context["config_bundle"]: config_output, context["ui_bundle"]: ui_output, context["atlas_bundle"]: atlas_output},
                    "catalog_source_key": self._source_key,
                    "fingerprints": fingerprints, "output_hashes": {str(path): _digest(path) for path in (config_output, ui_output, atlas_output)},
                    "draft_items": draft_items, "source_paths": {name: str(path) for name, path in sources.items()},
                    "animation": preview, "notice": notice}

    def save(self, candidate: dict) -> dict:
        selection, _ = self._selection()
        if candidate["item"]["name"] != selection["name"] or candidate["item"]["source_bundle"] != selection["bundle"]:
            raise ValueError("当前选择已改变，请重新导入动图。")
        context = self.context()
        if candidate.get("catalog_source_key") != self._source_key:
            raise ValueError("卡面目录来源在制作后发生变化，请刷新检测并重新导入动图。")
        if self.controller.draft_items != candidate["draft_items"] or any(
                str(self._source(name, context)) != path for name, path in candidate["source_paths"].items()):
            raise ValueError("作品集已改变，请重新导入动图。")
        for path, digest in {**candidate["fingerprints"], **candidate["output_hashes"]}.items():
            if not Path(path).is_file() or _digest(Path(path)) != digest:
                raise ValueError("素材、草稿或候选文件已改变，请重新导入。")
        items = [item for item in self.controller.draft_items if not (item.get("kind") == "visual_animation" and item.get("name") == selection["name"])] + [candidate["item"]]
        self.controller.emote_workspace._commit(candidate["staged"], items)
        self.controller.log(f"已保存动态资源：{selection['name']}")
        return candidate["item"]

    def remove(self, index: int) -> None:
        from .fairygui_movieclip import inspect_movieclip_package, remove_movieclip
        from .visual_config import replace_visual_config_bundle
        context = self.context()
        item = self.controller.draft_items[index]
        expected_tables = [table for table, info in context["tables"].items()
                           if any(target["name"] == item.get("name") for target in info["targets"])]
        if (item.get("kind") != "visual_animation" or item.get("bundle") != context["config_bundle"]
                or set(item.get("extra_bundles") or []) != {context["ui_bundle"], context["atlas_bundle"]}
                or not expected_tables or item.get("tables") != expected_tables
                or item.get("movieclip_url") != "ui://" + context["package_id"] + animation_identity(item["name"])):
            raise ValueError("动态草稿与当前游戏版本不一致，已停止移除；请保留草稿后检查版本。")
        items = [row for position, row in enumerate(self.controller.draft_items) if position != index]
        with self.controller.emote_workspace._prepare_folder("visual-remove-") as folder:
            ui_source = self._source(context["ui_bundle"], context)
            config_source = self._current_config(context, folder)
            ui_output = folder / context["ui_bundle"]
            config_output = folder / context["config_bundle"]
            atlas_output = folder / context["atlas_bundle"]
            raw = read_descriptor(ui_source)
            package = inspect_movieclip_package(raw)
            removed_raw = remove_movieclip(raw, item_id=animation_identity(item["name"]))
            clip = next(row for row in package["movieclips"] if row["id"] == animation_identity(item["name"]))
            atlas = read_atlas(self._source(context["atlas_bundle"], context))
            official_pixels = atlas.crop((0, 0, *context["base_size"])).tobytes()
            _clear_clip_pixels(atlas, package, clip, context["base_size"])
            if atlas.crop((0, 0, *context["base_size"])).tobytes() != official_pixels:
                raise ValueError("待移除的动画范围与官方界面重叠，已停止操作。")
            write_descriptor(ui_source, ui_output, removed_raw)
            write_atlas(self._source(context["atlas_bundle"], context), atlas_output, atlas)
            for position, table in enumerate(item["tables"]):
                destination = config_output if position == len(item["tables"]) - 1 else folder / f"config-{position}.bundle"
                replace_visual_config_bundle(config_source, destination, table, item["movieclip_url"], item["name"],
                                             restore_from=context["originals"][context["config_bundle"]])
                config_source = destination
            active = set().union(*(item_bundle_names(row) for row in items)) if items else set()
            staged = {context["config_bundle"]: config_output, context["ui_bundle"]: ui_output, context["atlas_bundle"]: atlas_output}
            for name in item_bundle_names(item):
                if name not in active:
                    staged[name] = None
            self.controller.emote_workspace._commit(staged, items)
