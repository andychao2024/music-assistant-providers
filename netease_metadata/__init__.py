"""云音乐元数据提供者 for Music Assistant UI (v2.0).
获取最新版本 https://gitee.com/andychao2020/music-assistant-providers
核心功能：优先从歌曲搜索结果提取专辑ID，精准匹配目标专辑 + 发行年份写入标签 + 精简日志
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast
from datetime import datetime
import re

import aiohttp.client_exceptions
from mashumaro import DataClassDictMixin

from music_assistant_models.config_entries import ConfigActionResult, ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ExternalID,
    ImageType,
    ProviderFeature,
    SortDirection,
    SortField,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    MediaItemImage,
    MediaItemMetadata,
    Track,
    UniqueList,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)

from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.throttle_retry import ThrottlerManager, throttle_with_retries
from music_assistant.helpers.json import json_loads
from music_assistant.models.metadata_provider import MetadataProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.provider import ProviderManifest
    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES: set[ProviderFeature] = {
    ProviderFeature.ARTIST_METADATA,
    ProviderFeature.ALBUM_METADATA,
    ProviderFeature.TRACK_METADATA,
}

class ConfigKeys:
    ENABLE_ARTIST_METADATA = "enable_artist_metadata"
    ENABLE_ALBUM_METADATA = "enable_album_metadata"
    ENABLE_TRACK_METADATA = "enable_track_metadata"
    ENABLE_IMAGES = "enable_images"
    API_URL = "api_url"

ACTION_TRIGGER_SCAN = "trigger_scan_missing_artist_metadata"
ACTION_TRIGGER_SCAN_ALL = "trigger_scan_all_artist_metadata"
ACTION_TRIGGER_SCAN_ALL_TRACKS = "trigger_scan_all_track_metadata"
ACTION_FILL_ARTIST_IMAGES = "trigger_fill_missing_artist_images"

# 后台任务统一提示文案（所有按钮复用）
TASK_STARTED_HINT = "正在后台运行（设置▶︎系统▶︎后台任务）可查看进度"

# framework 内置的 Scan missing artist metadata 任务 ID
SCAN_TASK_ID = "metadata_missing_artist_metadata_scan_v2"
# 插件自定义的"扫描全部艺术家"任务 ID
SCAN_ALL_TASK_ID = "netease_metadata_scan_all_artists_v2"
# 插件自定义的"扫描全部歌曲元数据"任务 ID
SCAN_ALL_TRACKS_TASK_ID = "netease_metadata_scan_all_tracks_v2"
# 插件自定义的"补齐缺失艺术家封面"任务 ID
FILL_IMAGES_TASK_ID = "netease_metadata_fill_artist_images_v2"

import re
SOUNDTRACK_SUFFIX_PATTERN = re.compile(r'\s*(电视原声带|电影原声带|原声大碟|OST|Original Soundtrack)\s*', re.IGNORECASE)
COMMON_SUFFIX_PATTERN = re.compile(r'\s*\([^)]*\)|\s*\[[^]]*\]|\s*-\s*.*$')

ARTIST_NAME_SEPARATORS = ['/', '\\', '|', ',', '；', ';', '+']
# 歌手名同名比较时去掉的噪声字符(空白/标点/括号),仅用于判断"是不是同一个名字"
ARTIST_NAME_NOISE_PATTERN = re.compile(
    r"""[\s\-_'’·.,&()（）\[\]【】《》「」"“”!！?？:：/\\|;；+]+"""
)
CACHE_TTL = 86400 * 7
# 实测 NCP Enhanced v4.40.1 + 网易云 API 阈值：
#   2 req/s 串行 20 次稳如狗；30 并发瞬时 10 个后开始 405 限流
#   限流冷却 60-90 秒（IP 维度黑名单）
# 因此插件侧保守用 2 req/s，宁可慢不可触发限流
API_RATE_LIMIT = 2
API_RATE_PERIOD = 1
# 补图任务更保守:实测 0.6s 间隔(约 1.7 req/s)连续 20 个后触发 405,而 3s 间隔稳定 200。
# 这里按 1.5s/次(0.67 req/s)走,并给 405 留整批冷却时间。
FILL_IMAGES_INTERVAL = 1.5
# 405 冷却:实测为 IP 维度(60-90s),给足 90s
FILL_IMAGES_COOLDOWN = 90
# 一次任务里最多容忍几轮 405 冷却,超过就结束本次(已补的已落库)
FILL_IMAGES_MAX_COOLDOWNS = 3
ALBUM_IMAGE_PARAM = "?param=500y500"
EMPTY_RESULT_MARKER = {"_empty_result": True}  # 标记"API 通了但无结果"，区别于 API 失败返回的 None

# 网易云的"占位头像"：这些文件并不是某位歌手的真实照片，而是网易在没有图片时
# 统一返回的通用图形。若把它们当封面写进库，就会出现"不同歌手拿到同一张图"。
#   - 18686200114669622.jpg：artist/detail 的 avatar 字段占位图
#   - 5639395138885805.jpg ：artist 的 cover / picUrl 字段占位图
#   - 109951165631025957.jpg：历史版本 DEFAULT_ARTIST_AVATAR_URL
PLACEHOLDER_IMAGE_IDS = (
    "18686200114669622",
    "5639395138885805",
    "109951165631025957",
)

@dataclass
class CloudMusicArtistDetail(DataClassDictMixin):
    id: int
    name: str
    cover: str | None = None
    avatar: str | None = None
    picUrl: str | None = None
    briefDesc: str | None = None
    musicBrainzId: str | None = None

@dataclass
class CloudMusicArtist(DataClassDictMixin):
    id: int
    name: str
    picUrl: str | None = None
    genre: str | None = None
    briefDesc: str | None = None
    musicBrainzId: str | None = None

@dataclass
class CloudMusicAlbum(DataClassDictMixin):
    id: int
    name: str
    picUrl: str | None = None
    publishTime: int | None = None
    description: str | None = None
    tags: str | None = None
    musicBrainzId: str | None = None

@dataclass
class CloudMusicTrack(DataClassDictMixin):
    id: int
    name: str
    ar: list[dict[str, Any]] = field(default_factory=list)
    al: dict[str, Any] = field(default_factory=dict)
    lyric: str | None = None
    genre: str | None = None
    description: str | None = None

def clean_artist_name(artist_name: str | None) -> str:
    if not artist_name:
        return ""

    cleaned_name = artist_name.strip()
    for sep in ARTIST_NAME_SEPARATORS:
        if sep in cleaned_name:
            cleaned_name = cleaned_name.split(sep)[0].strip()
            break

    return ' '.join(cleaned_name.split())

def parse_timestamp(timestamp_ms: int | None) -> int | None:
    if not timestamp_ms:
        return None

    try:
        return datetime.fromtimestamp(timestamp_ms // 1000).year
    except (ValueError, TypeError):
        return None

# iOS 客户端屏蔽明文 http 图片(ATS/混合内容),WebUI/Android 正常。
# 与 lxmusic 插件 _HTTPS_IMAGE_HOST_SUFFIXES 保持一致(均已验证 https 可达)。
_HTTPS_IMAGE_HOST_SUFFIXES = (
    "music.126.net",
    "kugou.com",
    "kgimg.com",
    "kuwo.cn",
    "gtimg.cn",
    "qqimg.net",
    "migu.cn",
    "mimgname.com",
)


def normalize_image_url(pic_url: str | None) -> str | None:
    """把白名单图床的 http:// 封面升级为 https://(iOS 屏蔽明文 http 图片)。"""
    if not pic_url or not pic_url.startswith("http://"):
        return pic_url
    rest = pic_url[len("http://"):]
    host = rest.split("/", 1)[0].split(":", 1)[0].lower()
    if any(host == s or host.endswith("." + s) for s in _HTTPS_IMAGE_HOST_SUFFIXES):
        return "https://" + rest
    return pic_url


def is_placeholder_image(path: str | None) -> bool:
    """判断图片 URL 是不是网易云的通用占位头像。

    真实封面各自有独立文件名；命中占位图说明这位歌手在网易云其实没有照片，
    此时宁可不写，也不要把同一张通用图形挂到多个歌手名下。
    """
    if not path:
        return False
    for placeholder_id in PLACEHOLDER_IMAGE_IDS:
        if placeholder_id in path:
            return True
    return False


def pick_real_image_url(*candidates: str | None) -> str | None:
    """按顺序取第一个可用的真实封面 URL，跳过空值和占位图。"""
    for candidate in candidates:
        if candidate and not is_placeholder_image(candidate):
            return candidate
    return None


def _upgrade_stored_images(item: Any) -> bool:
    """把库内条目已存封面里的白名单 http:// 升级为 https://,返回是否改动。

    iOS 屏蔽明文 http 图片;存量行里的旧封面在"刮削所有艺术家/歌曲"扫描时
    顺带升级,并经 update_item_in_library(overwrite=True) 整体替换落库,
    旧 http 条目不会残留(merge 路径会保留旧条目,overwrite 才会清除)。
    """
    images = item.metadata.images if (item is not None and item.metadata) else None
    if not images:
        return False
    upgraded = False
    new_images: UniqueList = UniqueList()
    for img in images:
        new_path = normalize_image_url(img.path) if isinstance(img.path, str) else img.path
        if new_path != img.path:
            new_images.append(replace(img, path=new_path))
            upgraded = True
        else:
            new_images.append(img)
    if upgraded:
        item.metadata.images = new_images
    return upgraded


def fix_album_image_url(pic_url: str | None) -> str | None:
    if not pic_url:
        return None
    pic_url = normalize_image_url(pic_url)
    if ALBUM_IMAGE_PARAM not in pic_url:
        return f"{pic_url}{ALBUM_IMAGE_PARAM}"
    return pic_url

def simplify_album_name(album_name: str) -> tuple[str, str]:
    simplified = COMMON_SUFFIX_PATTERN.sub('', album_name)
    core_name = simplified
    simplified = SOUNDTRACK_SUFFIX_PATTERN.sub('', simplified)
    return simplified.strip(), core_name.strip()

def calculate_album_match_score(target_name: str, candidate_name: str, target_artist: str, candidate_artist: str) -> float:
    score = 0.0
    
    if candidate_name.lower() == target_name.lower():
        score += 60
    elif simplify_album_name(candidate_name)[0].lower() == simplify_album_name(target_name)[0].lower():
        score += 40
    elif simplify_album_name(target_name)[0].lower() in candidate_name.lower():
        score += 20
    
    if SOUNDTRACK_SUFFIX_PATTERN.search(target_name) and SOUNDTRACK_SUFFIX_PATTERN.search(candidate_name):
        score += 20
    
    target_artist_lower = target_artist.lower()
    candidate_artist_lower = candidate_artist.lower()
    if target_artist_lower and (target_artist_lower in candidate_artist_lower or "群星" in candidate_artist_lower):
        score += 20
    
    return min(score, 100.0)

class CloudMusicMetadataProvider(MetadataProvider):
    throttler: ThrottlerManager
    
    api_url: str
    enable_artist_metadata: bool
    enable_album_metadata: bool
    enable_track_metadata: bool
    enable_images: bool

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        return (
            ConfigEntry(
                key=ConfigKeys.ENABLE_ARTIST_METADATA,
                type=ConfigEntryType.BOOLEAN,
                label="启用艺术家元数据获取",
                default_value=True,
                required=False,
            ),
            ConfigEntry(
                key=ConfigKeys.ENABLE_ALBUM_METADATA,
                type=ConfigEntryType.BOOLEAN,
                label="启用专辑元数据获取",
                default_value=True,
                required=False,
                description="优先从歌曲提取专辑ID + 发行年份写入标签",
            ),
            ConfigEntry(
                key=ConfigKeys.ENABLE_TRACK_METADATA,
                type=ConfigEntryType.BOOLEAN,
                label="启用歌曲元数据获取",
                default_value=True,
                required=False,
            ),
            ConfigEntry(
                key=ConfigKeys.ENABLE_IMAGES,
                type=ConfigEntryType.BOOLEAN,
                label="启用图片获取",
                default_value=True,
                required=False,
            ),
            ConfigEntry(
                key=ConfigKeys.API_URL,
                type=ConfigEntryType.STRING,
                label="自建云音乐API地址",
                description="你的自建云音乐API服务地址（如http://localhost:3003）",
                required=True,
                default_value="http://localhost:3003",
            ),
            ConfigEntry(
                key=ACTION_TRIGGER_SCAN,
                type=ConfigEntryType.ACTION,
                label="刮削缺失的艺术家",
                description="触发 Scan missing artist metadata 任务（会调用所有启用的元数据提供器）",
                action=ACTION_TRIGGER_SCAN,
            ),
            ConfigEntry(
                key=ACTION_TRIGGER_SCAN_ALL,
                type=ConfigEntryType.ACTION,
                label="刮削所有艺术家",
                description="强制刷新全部艺术家的元数据（含已有图片的，逐个重新获取）",
                action=ACTION_TRIGGER_SCAN_ALL,
            ),
            ConfigEntry(
                key=ACTION_TRIGGER_SCAN_ALL_TRACKS,
                type=ConfigEntryType.ACTION,
                label="刮削所有歌曲",
                description="强制刷新全部歌曲的元数据（含歌词/封面，逐个重新获取）",
                action=ACTION_TRIGGER_SCAN_ALL_TRACKS,
            ),
            ConfigEntry(
                key=ACTION_FILL_ARTIST_IMAGES,
                type=ConfigEntryType.ACTION,
                label="补齐缺失的艺术家封面",
                description=(
                    "只给仍然没有封面的艺术家从网易云补一张图；已有封面（含豆瓣/其他源）一律不动。"
                    "不依赖 MusicBrainz ID，可绕过 MA “无 MBID 不调用在线元数据提供器”的限制。"
                ),
                action=ACTION_FILL_ARTIST_IMAGES,
            ),
        )

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """处理 provider 设置页中的按钮点击"""
        # 所有按钮统一返回提示文案（hermes-studio 前端把 message 渲染为 toast）
        if action == ACTION_TRIGGER_SCAN:
            self.logger.debug("[云音乐元数据] 触发 Scan missing metadata 任务")
            # MA 2.11: 该任务 id 已由 core 以调度任务形式注册,run_task 直接入队,
            # 避免 run_background_task 用同 id 抢占/替换 core 的每日扫描任务;
            # 2.10.x 无此入口时回退为手动后台任务。
            try:
                self.mass.tasks.run_task(SCAN_TASK_ID)
            except Exception:
                # run_task 不可用(<=2.10)或该调度任务被禁用时用后台任务兜底;
                # 2.11 用独立 id,避免 run_background_task 抢占 core 的同 id 调度任务
                handler = getattr(
                    self.mass.metadata, "_scan_missing_metadata", None
                ) or getattr(self.mass.metadata, "_scan_missing_artist_metadata")
                self.mass.tasks.run_background_task(
                    task_id=f"{SCAN_TASK_ID}_manual",
                    name="Scan missing metadata",
                    handler=handler,
                )
            return ConfigActionResult(message=TASK_STARTED_HINT)
        if action == ACTION_TRIGGER_SCAN_ALL:
            self.logger.debug("[云音乐元数据] 触发扫描全部艺术家任务")
            self.mass.tasks.run_background_task(
                task_id=SCAN_ALL_TASK_ID,
                name="Scan all artist metadata",
                handler=self._scan_all_artist_metadata,
            )
            return ConfigActionResult(message=TASK_STARTED_HINT)
        if action == ACTION_TRIGGER_SCAN_ALL_TRACKS:
            self.logger.debug("[云音乐元数据] 触发扫描全部歌曲任务")
            self.mass.tasks.run_background_task(
                task_id=SCAN_ALL_TRACKS_TASK_ID,
                name="Scan all track metadata",
                handler=self._scan_all_track_metadata,
            )
            return ConfigActionResult(message=TASK_STARTED_HINT)
        if action == ACTION_FILL_ARTIST_IMAGES:
            self.logger.debug("[云音乐元数据] 触发补齐缺失艺术家封面任务")
            self.mass.tasks.run_background_task(
                task_id=FILL_IMAGES_TASK_ID,
                name="Fill missing artist images",
                handler=self._fill_missing_artist_images,
            )
            return ConfigActionResult(message=TASK_STARTED_HINT)
        raise ActionUnavailable(f"未知动作: {action}")

    async def handle_async_init(self) -> None:
        self.cache = self.mass.cache

        self.api_url = self.config.get_value(ConfigKeys.API_URL, "").rstrip("/")
        self.enable_artist_metadata = self.config.get_value(ConfigKeys.ENABLE_ARTIST_METADATA, True)
        self.enable_album_metadata = self.config.get_value(ConfigKeys.ENABLE_ALBUM_METADATA, True)
        self.enable_track_metadata = self.config.get_value(ConfigKeys.ENABLE_TRACK_METADATA, True)
        self.enable_images = self.config.get_value(ConfigKeys.ENABLE_IMAGES, True)

        # retry_attempts=1: 单次失败即放弃，避免重试加剧 IP 限流
        # 失败的艺术家自然会被上层 catch 跳过，不影响整个 Scan
        self.throttler = ThrottlerManager(rate_limit=API_RATE_LIMIT, period=API_RATE_PERIOD, retry_attempts=1, initial_backoff=10)

        if not self.api_url:
            self.logger.error("[云音乐元数据] API地址未配置，插件将无法正常工作")
        else:
            self.logger.info("[云音乐元数据] v2.3 初始化完成（适配 MA 2.11.x；支持补齐缺失艺术家封面）")

    async def get_artist_metadata(self, artist: Artist) -> MediaItemMetadata | None:
        self.logger.debug("[网易云] get_artist_metadata 被调用: %s", artist.name)
        if not self.enable_artist_metadata:
            return None
        
        cleaned_artist_name = clean_artist_name(artist.name)
        if not cleaned_artist_name:
            return None
        
        try:
            # 用 cloudsearch 而不是 search:两者走不同上游,search 被路由级 405
            # 封禁时 cloudsearch 通常仍可用;并且取 10 条便于按名字挑同名候选。
            search_data = await self._get_data(
                endpoint="cloudsearch",
                keywords=cleaned_artist_name,
                type=100,
                limit=10
            )

            if not search_data or search_data.get("_empty_result") or not search_data.get("result", {}).get("artists"):
                self.logger.debug("[云音乐元数据] 艺术家匹配失败: %s (未找到相关结果)", cleaned_artist_name)
                return None

            # 只接受同名候选。旧版直接取 artists[0],会把 "Hawk Nelson" 的请求
            # 匹配到网易已合并的 "Jonathan Steingard"(首条),于是两位歌手共用一张头像。
            target_key = self._normalize_artist_key(cleaned_artist_name)
            hit_raw = self._pick_same_name_artist(
                search_data["result"]["artists"], cleaned_artist_name
            )
            if not hit_raw or not target_key:
                self.logger.debug(
                    "[云音乐元数据] 艺术家匹配失败: %s (无同名候选)", cleaned_artist_name
                )
                return None

            artist_search_data = CloudMusicArtist.from_dict(hit_raw)
            
            detail_data = await self._get_data(
                endpoint="artist/detail",
                id=artist_search_data.id
            )
            
            artist_detail = None
            if detail_data and detail_data.get("code") == 200 and detail_data.get("data", {}).get("artist"):
                try:
                    artist_detail = CloudMusicArtistDetail.from_dict(detail_data["data"]["artist"])
                except Exception:
                    pass
            
            metadata = self._build_artist_metadata_v175(artist, artist_search_data, artist_detail)
            self.logger.debug("[云音乐元数据] 艺术家匹配成功: %s", cleaned_artist_name)
            return metadata
            
        except Exception as e:
            self.logger.exception("[云音乐元数据] 艺术家元数据获取失败: %s", cleaned_artist_name)
            return None

    async def _extract_album_id_from_songs(self, search_keywords: list[str], album_name: str, artist_name: str) -> str | None:
        for idx, keyword in enumerate(search_keywords):
            search_data = await self._get_data(endpoint="search", keywords=keyword, type=1, limit=20)
            
            if not search_data or not search_data.get("result", {}).get("songs"):
                continue
            
            album_map: dict[str, dict[str, Any]] = {}
            for song in search_data["result"]["songs"]:
                album_info = song.get("album", {})
                album_id = str(album_info.get("id", ""))
                album_name_api = album_info.get("name", "")
                
                if album_id and album_name_api:
                    album_map[album_id] = album_info
            
            if not album_map:
                continue
            
            target_album_id = None
            max_score = 0.0
            for album_id, album_info in album_map.items():
                score = calculate_album_match_score(album_name, album_info.get("name", ""), 
                                                  artist_name, album_info.get("artist", {}).get("name", "群星"))
                
                if score > max_score:
                    max_score = score
                    target_album_id = album_id
            
            if target_album_id and max_score >= 50:
                self.logger.debug("[云音乐元数据] 专辑匹配成功: %s (从歌曲提取ID: %s, 匹配得分: %.1f)", 
                              album_name, target_album_id, max_score)
                return target_album_id
        
        self.logger.debug("[云音乐元数据] 专辑匹配失败: %s (歌曲搜索未找到有效专辑ID)", album_name)
        return None

    async def get_album_metadata(self, album: Album) -> MediaItemMetadata | None:
        if not self.enable_album_metadata:
            return None
        
        original_artists = album.artists.copy() if album.artists else []
        original_album_name = f"{album.name} {album.version}" if album.version else album.name
        cleaned_album_name = original_album_name.strip()
        artist_name = clean_artist_name(original_artists[0].name) if original_artists else ""
        
        search_strategies = []
        if artist_name.strip().lower() != "various artists" and artist_name:
            search_strategies.append(f"{cleaned_album_name} {artist_name}")
        search_strategies.append(cleaned_album_name)
        simplified_name, _ = simplify_album_name(cleaned_album_name)
        if simplified_name:
            search_strategies.append(f"{simplified_name} 电视原声带")
        search_strategies = list(dict.fromkeys([s for s in search_strategies if s.strip()]))
        
        if not search_strategies:
            album.artists = original_artists
            return None
        
        try:
            target_album_id = await self._extract_album_id_from_songs(search_strategies, cleaned_album_name, artist_name)
            
            album_data_raw = {}
            if target_album_id:
                album_detail = await self._get_data(endpoint="album", id=target_album_id)
                if album_detail and album_detail.get("code") == 200:
                    album_data_raw = album_detail.get("album", {})
            else:
                search_data = None
                for keyword in search_strategies:
                    search_params = {"keywords": keyword, "type": 10, "limit": 10}
                    mbid = album.get_external_id(ExternalID.MB_RELEASEGROUP)
                    if mbid:
                        search_params["mbid"] = mbid
                    
                    search_data = await self._get_data(endpoint="search", **search_params)
                    if search_data and search_data.get("result", {}).get("albums"):
                        break
                
                if not search_data or not search_data.get("result", {}).get("albums"):
                    search_data = await self._get_data(endpoint="search", keywords=cleaned_album_name, type=10, limit=10)
                    if not search_data or not search_data.get("result", {}).get("albums"):
                        self.logger.debug("[云音乐元数据] 专辑匹配失败: %s (专辑搜索无结果)", cleaned_album_name)
                        album.artists = original_artists
                        return None
                
                albums = search_data["result"]["albums"]
                scored_albums = [(item, calculate_album_match_score(cleaned_album_name, item.get("name", ""), 
                                                                   artist_name, item.get("artist", {}).get("name", "群星"))) 
                               for item in albums]
                scored_albums.sort(key=lambda x: x[1], reverse=True)
                best_album, max_score = scored_albums[0]
                
                if max_score < 30:
                    self.logger.debug("[云音乐元数据] 专辑匹配失败: %s (匹配得分过低: %.1f)", cleaned_album_name, max_score)
                    album.artists = original_artists
                    return None
                
                album_id = best_album.get("id")
                if not album_id:
                    album.artists = original_artists
                    return None
                
                self.logger.debug("[云音乐元数据] 专辑匹配成功: %s (专辑搜索ID: %s, 匹配得分: %.1f)", 
                              cleaned_album_name, album_id, max_score)
                
                album_detail = await self._get_data(endpoint="album", id=album_id)
                album_data_raw = album_detail.get("album", best_album) if (album_detail and album_detail.get("code") == 200) else best_album
            
            return await self._build_album_metadata_from_raw(album, album_data_raw, original_artists)
            
        except Exception as e:
            self.logger.error("[云音乐元数据] 专辑元数据获取失败: %s, 原因: %s", cleaned_album_name, str(e)[:200])
            album.artists = original_artists
            return None

    async def _build_album_metadata_from_raw(self, album: Album, album_data_raw: dict[str, Any], original_artists: list[Artist]) -> MediaItemMetadata | None:
        if not album_data_raw:
            return None
        
        # 防御：id/name 为 null 时 CloudMusicAlbum.from_dict() 会抛异常
        if not album_data_raw.get("id") or not album_data_raw.get("name"):
            self.logger.debug("[云音乐元数据] 专辑详情缺少必要字段 (id/name), 跳过: album_id=%s", album_data_raw.get("id"))
            return None
        album_data = CloudMusicAlbum.from_dict(album_data_raw)
        album_data.picUrl = fix_album_image_url(album_data_raw.get("picUrl") or album_data.picUrl)
        
        album_desc = album_data_raw.get("description", "").strip()
        album_data.description = album_desc
        
        tag_list = []
        release_year = parse_timestamp(album_data.publishTime)
        if release_year:
            tag_list.append(f"发行年份:{release_year}")
            if not album.year:
                album.year = release_year
        
        if album_data_raw.get("tags") and album_data_raw.get("tags").strip():
            tag_list.extend([t.strip() for t in album_data_raw.get("tags").split(',') if t.strip()])
        if album_data_raw.get("subType") and album_data_raw.get("subType").strip():
            tag_list.append(album_data_raw.get("subType").strip())
        if album_data_raw.get("company") and album_data_raw.get("company").strip():
            tag_list.append(f"{album_data_raw.get('company').strip()}")
        
        album_data.tags = ','.join(list(set(tag_list))) if tag_list else None
        
        metadata = MediaItemMetadata()
        metadata.description = album_data.description or ""
        if album_data.tags:
            metadata.genres = set(album_data.tags.split(','))
        if self.enable_images and album_data.picUrl:
            metadata.images = UniqueList()
            metadata.images.append(
                MediaItemImage(type=ImageType.THUMB, path=album_data.picUrl, provider=self.instance_id, remotely_accessible=True)
            )
        
        if album_data.musicBrainzId and not album.get_external_id(ExternalID.MB_RELEASEGROUP) and album.provider == "library":
            album.add_external_id(ExternalID.MB_RELEASEGROUP, album_data.musicBrainzId)
            asyncio.create_task(self.mass.music.albums.update_item_in_library(album.item_id, album))
        
        album.artists = original_artists
        if not album.artists and album_data_raw.get("artist", {}).get("name"):
            artist_from_api = Artist(
                name=album_data_raw.get("artist", {}).get("name"),
                provider="library",
                item_id=f"api_{album_data_raw.get('artist', {}).get('id', '0')}"
            )
            album.artists = [artist_from_api]
        
        return metadata

    async def get_track_metadata(self, track: Track) -> MediaItemMetadata | None:
        if not self.enable_track_metadata:
            return None
        
        original_track_name = f"{track.name} {track.version}" if track.version else track.name
        cleaned_track_name = original_track_name.strip()
        artist_name = ""
        
        for track_artist in track.artists:
            artist_name = clean_artist_name(track_artist.name)
        
        search_keyword = f"{cleaned_track_name} {artist_name}".strip()
        if not search_keyword:
            return None
        
        try:
            search_params = {"keywords": search_keyword, "type": 1, "limit": 1}
            if track.mbid:
                search_params["mbid"] = track.mbid
            
            data = await self._get_data(endpoint="search", **search_params)
            if not data or not data.get("result", {}).get("songs"):
                self.logger.debug("[云音乐元数据] 歌曲匹配失败: %s (未找到相关结果)", search_keyword)
                return None
            
            track_data = CloudMusicTrack.from_dict(data["result"]["songs"][0])
            if "picUrl" in track_data.al:
                track_data.al["picUrl"] = fix_album_image_url(track_data.al["picUrl"])
            
            metadata = self._build_track_metadata(track, track_data)
            self.logger.debug("[云音乐元数据] 歌曲匹配成功: %s", search_keyword)
            return metadata
            
        except Exception as e:
            self.logger.exception("[云音乐元数据] 歌曲元数据获取失败: %s", search_keyword)
            return None

    @staticmethod
    async def _resolve_artist(artists_ctrl, item: ItemMapping) -> Artist:
        """ItemMapping → 完整 Artist(兼容两个版本的方法签名)。

        MA 2.11.x: artist_from_item_mapping 是同步方法;
        MA 2.10.x: 同名方法是 async 的。返回协程时 await 取回结果。
        """
        resolved = artists_ctrl.artist_from_item_mapping(item)
        if asyncio.iscoroutine(resolved):
            return await cast("Any", resolved)
        return cast("Artist", resolved)

    def _has_valid_artist_images(self, artist: Artist) -> bool:
        if not self.enable_images:
            return False
        if not hasattr(artist, 'images') or not artist.images:
            return False
        valid_images = [img for img in artist.images if img.path and img.type == ImageType.THUMB]
        return len(valid_images) > 0

    async def _iter_all_library_items(
        self,
        controller,
        item_kind: str,
        page_size: int = 25,
    ) -> list:
        """分页遍历库内全部 items，失败时记日志并中断。

        item_kind 只用于日志（如"艺术家"/"歌曲"）。
        返回所有成功拉取的 item；上层再自行按需处理。
        """
        all_items: list = []
        offset = 0
        while True:
            try:
                batch = await controller.get_library_items_by_query(
                    limit=page_size,
                    offset=offset,
                    # MA 2.11: order_by(str) → sort_field(SortField) + sort_direction
                    sort_field=SortField.SORT_NAME,
                    sort_direction=SortDirection.ASC,
                    collapse_collections=False,
                )
            except Exception as err:
                self.logger.warning(
                    "[云音乐元数据] 拉取%s列表失败(offset=%s): %s",
                    item_kind, offset, err,
                )
                break
            if not batch:
                break
            all_items.extend(batch)
            offset += page_size
            if len(batch) < page_size:
                break
        return all_items

    async def _scan_all_artist_metadata(self) -> None:
        """强制刷新全部艺术家的元数据（含已有图片/描述的，逐个重新获取）。

        参考官方 Scan missing artist metadata 任务，但遍历所有艺术家并
        force_refresh=True，确保每个艺术家都重新走一遍元数据提供器。
        """
        from music_assistant.controllers.tasks.context import (
            report_current_task_failure,
            update_current_task_progress_from_index,
            update_current_task_progress_text,
        )

        update_current_task_progress_text("正在查询全部艺术家...")
        artists_ctrl = self.mass.music.artists
        all_artists: list[Artist] = await self._iter_all_library_items(
            artists_ctrl, "艺术家", page_size=25
        )
        if not all_artists:
            update_current_task_progress_text("没有艺术家需要刷新")
            return None

        total = len(all_artists)
        update_current_task_progress_text(f"共 {total} 位艺术家，开始强制刷新...")
        healed = 0
        for index, artist in enumerate(all_artists, 1):
            try:
                update_current_task_progress_from_index(
                    index, total, f"刷新艺术家 {index}/{total}: {artist.name}",
                )
                if isinstance(artist, ItemMapping):
                    artist = await self._resolve_artist(artist, artists_ctrl)
                # 存量封面自愈:库里早期写入的是 http:// 封面(iOS 屏蔽明文 http 图片,
                # WebUI/Android 正常)。MA 落库对 images 是 merge(旧条目保留在首位),
                # 所以先把库里已存封面升级为 https:// 并用 overwrite=True 整体替换落库
                # (完整 DB 对象写回,不会丢失其余元数据),之后 force_refresh 的 merge
                # 产生的新条目与升级后 path 相同,merge_lists 去重,旧 http 不再残留。
                if _upgrade_stored_images(artist):
                    healed += 1
                    await artists_ctrl.update_item_in_library(
                        artist.item_id, artist, overwrite=True
                    )
                await self.mass.metadata._update_artist_metadata(artist, force_refresh=True)
            except Exception as err:
                report_current_task_failure(f"{artist.name}: {err}")
                self.logger.warning("[云音乐元数据] 刷新艺术家 %s 失败: %s", artist.name, err)
        update_current_task_progress_text(
            f"全部 {total} 位艺术家刷新完成（存量封面升级 https: {healed}）"
        )
        return None

    async def _fill_missing_artist_images(self) -> None:
        """给仍然没有封面的艺术家从网易云补一张图（只补不删）。

        MA 的 enrichment 用 ``artist.mbid`` 作为在线元数据提供器的总开关，
        没有 MBID 的艺术家（大量华语/小众歌手）连网易云都不会问。这里绕过该门禁：
        自己查一次网易云，通过 ``replace_metadata(provider_images=...)`` 只替换
        本插件自己的图片槽位，已有图片（豆瓣/其他源/本插件旧图）一律不动。

        匹配规则只接受同名（忽略大小写/空格/标点）候选，不做模糊猜测，
        避免重演"不同歌手拿到同一张头像"。
        """
        from music_assistant.controllers.tasks.context import (
            report_current_task_failure,
            update_current_task_progress_from_index,
            update_current_task_progress_text,
        )

        update_current_task_progress_text("正在查询缺少封面的艺术家...")
        artists_ctrl = self.mass.music.artists
        all_artists: list[Artist] = await self._iter_all_library_items(
            artists_ctrl, "艺术家", page_size=25
        )

        # 第一步：清理本插件早先误写入的占位头像（旧版把 detail.avatar 占位图当了封面）。
        # 只动 self.instance_id 自己的图片槽位，其他提供器（豆瓣/音乐源等）的图一律不碰。
        purged = 0
        for artist in all_artists:
            if not isinstance(artist, Artist):
                continue
            images = artist.metadata.images if artist.metadata else None
            if not images:
                continue
            own = [img for img in images if img.provider == self.instance_id]
            if not own or not any(is_placeholder_image(img.path) for img in own):
                continue
            try:
                # 清掉本插件槽位里的占位图；仍有真实图时保留真实图
                keep = [img for img in own if not is_placeholder_image(img.path)]
                await artists_ctrl.replace_metadata(
                    artist.item_id, None, {self.instance_id: keep}
                )
                purged += 1
                self.logger.info(
                    "[云音乐元数据] 已清除占位封面: %s（%s）", artist.name, artist.item_id
                )
            except Exception as err:
                self.logger.warning("[云音乐元数据] 清除占位封面失败 %s: %s", artist.name, err)

        missing = [
            artist for artist in all_artists if not self._has_valid_artist_thumb(artist)
        ]
        if not missing:
            update_current_task_progress_text(
                f"没有缺少封面的艺术家（清理占位封面 {purged} 位）"
            )
            return None

        total = len(missing)
        update_current_task_progress_text(
            f"共 {total} 位艺术家缺少封面（已清理占位封面 {purged} 位），开始从网易云补图..."
        )
        filled = 0
        missed = 0
        cool_downs = 0
        aborted = False
        for index, artist in enumerate(missing, 1):
            try:
                update_current_task_progress_from_index(
                    index, total, f"补图 {index}/{total}: {artist.name}",
                )
                if isinstance(artist, ItemMapping):
                    artist = await self._resolve_artist(artist, artists_ctrl)
                # 被限流时冷却后重试同一位(而不是跳过),否则恰好把被挡的那位漏掉
                image = None
                while True:
                    try:
                        image = await self._fetch_artist_thumb(artist.name)
                        cool_downs = 0  # 取通了就重置"连续限流"计数
                        break
                    except (RateLimited, RetriesExhausted) as err:
                        cool_downs += 1
                        if cool_downs > FILL_IMAGES_MAX_COOLDOWNS:
                            aborted = True
                            break
                        wait = FILL_IMAGES_COOLDOWN
                        self.logger.info(
                            "[云音乐元数据] 网易云限流，暂停 %ss 后重试 %s（第 %s 次）: %s",
                            wait, artist.name, cool_downs, err,
                        )
                        update_current_task_progress_text(
                            f"网易云限流中，暂停 {wait} 秒后继续（第 {cool_downs} 次）"
                        )
                        await asyncio.sleep(wait)
                if aborted:
                    break
                if not image:
                    missed += 1
                    self.logger.debug("[云音乐元数据] 补图未命中: %s", artist.name)
                else:
                    await self.mass.music.artists.replace_metadata(
                        artist.item_id, None, {self.instance_id: [image]}
                    )
                    filled += 1
                    self.logger.debug("[云音乐元数据] 补图成功: %s", artist.name)
                # 无论是否命中都固定间隔,避免连发触发 405(实测 0.6s 间隔会累积触发)
                await asyncio.sleep(FILL_IMAGES_INTERVAL)
            except Exception as err:
                report_current_task_failure(f"{artist.name}: {err}")
                self.logger.warning("[云音乐元数据] 补图 %s 失败: %s", artist.name, err)
        summary = f"补图完成：{total} 位缺封面，成功补上 {filled} 位，{missed} 位网易云无真实图"
        if purged:
            summary += f"（另清除占位封面 {purged} 位）"
        if aborted:
            summary += f"（被限流提前结束，已补 {filled} 位）"
        update_current_task_progress_text(summary)
        return None

    def _has_valid_artist_thumb(self, artist: Any) -> bool:
        """判断艺术家是否已经有可用封面（任一真实 THUMB 图都算有）。

        网易云的通用占位头像不算"有封面"，否则早期被占位图污染的条目
        会被永远跳过，界面也一直是那张通用图形。
        """
        images = artist.metadata.images if getattr(artist, "metadata", None) else None
        if not images:
            return False
        return any(
            img.path and img.type == ImageType.THUMB and not is_placeholder_image(img.path)
            for img in images
        )

    @staticmethod
    def _normalize_artist_key(name: str | None) -> str:
        """归一化歌手名用于同名比较：小写、去掉空白与常见标点。

        只用于"是否同一个名字"的判定，不做相似度猜测，所以去得越干净越好。
        """
        if not name:
            return ""
        return ARTIST_NAME_NOISE_PATTERN.sub("", name.lower().strip())

    def _pick_same_name_artist(
        self, candidates: list[dict[str, Any]], target_name: str
    ) -> dict[str, Any] | None:
        """从搜索候选里挑出与目标同名的那个。

        网易常有多个同名歌手条目（如 "DJ ILHAM" 有 4 条），其中只有部分带真实
        封面。优先返回自带真实封面的同名候选，避免随手取首条拿到空图，也绝不
        退回名字不同的候选（那正是"不同歌手共用头像"的成因）。
        """
        target_key = self._normalize_artist_key(target_name)
        if not target_key:
            return None
        same_name = [
            cand
            for cand in candidates
            if self._normalize_artist_key(cand.get("name")) == target_key
        ]
        if not same_name:
            return None
        for cand in same_name:
            pic = cand.get("picUrl")
            # 空 picUrl 不算"有图"（is_placeholder_image(None) 为 False，必须单独判空）
            if pic and not is_placeholder_image(pic):
                return cand
        return same_name[0]

    async def _fetch_artist_thumb(self, artist_name: str) -> MediaItemImage | None:
        """按歌手名从网易云取一张封面，只接受同名候选。

        先取 ``cloudsearch``（它走的上游与 ``search`` 不同：``search`` 被
        路由级 405 封禁时 ``cloudsearch`` 通常仍可用），只有详情接口的
        ``avatar``/``cover`` 能补上直接搜索里 picUrl 为空的情况。
        """
        if not self.enable_images:
            return None
        # 多艺术家名(如 "黄绮珊/希林娜依高")被 clean_artist_name 拆成第一位后,
        # 用第一位的结果补图会张冠李戴;这种情况直接放弃,交给官网/人工
        if any(sep in (artist_name or "") for sep in ARTIST_NAME_SEPARATORS):
            self.logger.debug("[云音乐元数据] 补图跳过组合名艺术家: %s", artist_name)
            return None
        cleaned_name = clean_artist_name(artist_name)
        if not cleaned_name:
            return None

        search_data = await self._get_data(
            endpoint="cloudsearch", keywords=cleaned_name, type=100, limit=10
        )
        if not search_data or search_data.get("_empty_result"):
            return None
        candidates = (search_data.get("result") or {}).get("artists") or []
        target_key = self._normalize_artist_key(cleaned_name)
        if not target_key:
            return None

        hit = self._pick_same_name_artist(candidates, cleaned_name)
        if hit is None:
            return None

        pic_url = pick_real_image_url(hit.get("picUrl"))
        # 直接搜索结果 picUrl 为空时,详情接口的 avatar/cover 往往仍有图;
        # 但这两个字段在"该歌手无照片"时会返回通用占位图,必须过滤掉。
        if not pic_url and hit.get("id") is not None:
            detail_data = await self._get_data(endpoint="artist/detail", id=hit.get("id"))
            if detail_data and detail_data.get("code") == 200:
                detail_artist = (detail_data.get("data") or {}).get("artist") or {}
                pic_url = pick_real_image_url(
                    detail_artist.get("avatar"),
                    detail_artist.get("picUrl"),
                    detail_artist.get("cover"),
                )
        if not pic_url:
            self.logger.debug("[云音乐元数据] 补图跳过(仅有占位图): %s", artist_name)
            return None
        pic_url = normalize_image_url(pic_url)
        if not pic_url:
            return None
        return MediaItemImage(
            type=ImageType.THUMB,
            path=pic_url,
            provider=self.instance_id,
            remotely_accessible=True,
        )

    async def _scan_all_track_metadata(self) -> None:
        """强制刷新全部歌曲元数据（含歌词/封面，逐个重新获取）。

        仿照 _scan_all_artist_metadata，遍历库内所有歌曲并
        force_refresh=True 逐个重新走一遍元数据提供器。
        """
        from music_assistant.controllers.tasks.context import (
            report_current_task_failure,
            update_current_task_progress_from_index,
            update_current_task_progress_text,
        )

        update_current_task_progress_text("正在查询全部歌曲...")
        tracks_ctrl = self.mass.music.tracks
        all_tracks: list[Track] = await self._iter_all_library_items(
            tracks_ctrl, "歌曲", page_size=50
        )
        if not all_tracks:
            update_current_task_progress_text("没有歌曲需要刷新")
            return None

        total = len(all_tracks)
        update_current_task_progress_text(f"共 {total} 首歌曲，开始强制刷新...")
        healed = 0
        for index, track in enumerate(all_tracks, 1):
            try:
                update_current_task_progress_from_index(
                    index, total, f"刷新歌曲 {index}/{total}: {track.name}",
                )
                # 存量封面自愈,同艺术家扫描:升级库里 http:// 封面为 https:// 后
                # overwrite=True 整体替换落库(完整 DB 对象写回,专辑/艺人关系不变)
                if _upgrade_stored_images(track):
                    healed += 1
                    await tracks_ctrl.update_item_in_library(
                        track.item_id, track, overwrite=True
                    )
                await self.mass.metadata._update_track_metadata(track, force_refresh=True)
            except Exception as err:
                report_current_task_failure(f"{track.name}: {err}")
                self.logger.warning("[云音乐元数据] 刷新歌曲 %s 失败: %s", track.name, err)
        update_current_task_progress_text(
            f"全部 {total} 首歌曲刷新完成（存量封面升级 https: {healed}）"
        )
        return None

    @use_cache(CACHE_TTL, persistent=True, cache_none=True)
    @throttle_with_retries
    async def _get_data(self, endpoint: str, **kwargs: Any) -> dict[str, Any] | None:
        if not self.api_url:
            return None
        
        url = f"{self.api_url}/{endpoint}"
        try:
            async with self.mass.http_session.get(
                url, params=kwargs, ssl=False, timeout=aiohttp.ClientTimeout(total=5)
            ) as response:
                if response.status in (429, 405):
                    # 429 标准限流，405 是网易云 API 反爬伪装成 "Method Not Allowed"
                    # 实测限流冷却 60-90 秒（IP 维度黑名单），给足冷却时间
                    backoff_time = int(response.headers.get("Retry-After", 90))
                    raise ResourceTemporarilyUnavailable("API限流", backoff_time=backoff_time)
                if response.status in (502, 503):
                    raise ResourceTemporarilyUnavailable("服务器临时不可用", backoff_time=10)
                if response.status in (400, 401, 404):
                    return None
                response.raise_for_status()
                result = await response.json(loads=json_loads)
                # 把"API 通了但 result 是空集合"包装成 marker，让缓存层能缓存避免重复查询
                if isinstance(result, dict) and isinstance(result.get("result"), dict):
                    res = result["result"]
                    if all(not res.get(k) for k in ("artists", "albums", "songs", "playlists")):
                        return EMPTY_RESULT_MARKER
                return result
        except ResourceTemporarilyUnavailable:
            raise
        except Exception:
            return None

    def _build_artist_metadata_v175(self, artist: Artist, artist_search: CloudMusicArtist, artist_detail: CloudMusicArtistDetail | None = None) -> MediaItemMetadata:
        metadata = MediaItemMetadata()
        use_detail = artist_detail is not None

        if use_detail and artist_detail.briefDesc:
            metadata.description = artist_detail.briefDesc.strip()
        elif artist_search.briefDesc:
            metadata.description = artist_search.briefDesc.strip()
        else:
            metadata.description = ""

        metadata.genres = {artist_search.genre} if artist_search.genre else set()
        if self.enable_images:
            metadata.images = UniqueList()
            if use_detail:
                # 顺序按可信度排:搜索结果的 picUrl 是真实封面;detail 的 avatar
                # 在无照片时会给通用占位图,所以放在后面且逐项过滤占位图。
                pic_url = pick_real_image_url(
                    artist_search.picUrl,
                    artist_detail.picUrl,
                    artist_detail.avatar,
                    artist_detail.cover,
                )
            else:
                pic_url = pick_real_image_url(artist_search.picUrl)
            if pic_url:
                metadata.images.append(
                    MediaItemImage(type=ImageType.THUMB, path=normalize_image_url(pic_url), provider=self.instance_id, remotely_accessible=True)
                )
        
        mbid = artist_detail.musicBrainzId if use_detail else artist_search.musicBrainzId
        if mbid and not artist.mbid and artist.provider == "library":
            if isinstance(artist, ItemMapping):
                artist = self.mass.music.artists.artist_from_item_mapping(artist)
            artist.mbid = mbid
            asyncio.create_task(self.mass.music.artists.update_item_in_library(artist.item_id, artist))
        
        return metadata

    def _build_track_metadata(self, track: Track, track_data: CloudMusicTrack) -> MediaItemMetadata:
        metadata = MediaItemMetadata()
        metadata.lyrics = track_data.lyric or ""
        metadata.genres = {track_data.genre} if track_data.genre else set()
        metadata.description = track_data.description or ""
        
        if self.enable_images and (pic_url := track_data.al.get("picUrl")):
            metadata.images = UniqueList()
            metadata.images.append(
                MediaItemImage(type=ImageType.THUMB, path=fix_album_image_url(pic_url), provider=self.instance_id, remotely_accessible=True)
            )
        
        artist_mbid = track_data.ar[0].get("musicBrainzId") if track_data.ar else None
        if artist_mbid:
            for track_artist in track.artists:
                if not track_artist.mbid and track_artist.provider == "library":
                    if isinstance(track_artist, ItemMapping):
                        track_artist = self.mass.music.artists.artist_from_item_mapping(track_artist)
                    track_artist.mbid = artist_mbid
                    asyncio.create_task(self.mass.music.artists.update_item_in_library(track_artist.item_id, track_artist))
        
        return metadata

async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    return CloudMusicMetadataProvider(mass, manifest, config, SUPPORTED_FEATURES)