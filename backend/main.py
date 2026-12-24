import os
import re
import json
import asyncio
import base64
import tempfile
import subprocess
import threading
import traceback
import time
from datetime import datetime, timezone
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from typing import Any

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import StreamingResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from openai import OpenAI

try:
    import evidence_store
except ImportError:
    from backend import evidence_store

try:
    from content_router import (
        build_metadata_route_prompt,
        ContentRoutingError,
        build_content_route_prompt,
        metadata_precheck,
        normalize_content_route,
        normalize_metadata_route,
    )
except ImportError:
    from backend.content_router import (
        build_metadata_route_prompt,
        ContentRoutingError,
        build_content_route_prompt,
        metadata_precheck,
        normalize_content_route,
        normalize_metadata_route,
    )

try:
    from douyin_links import extract_douyin_video_url
except ImportError:
    from backend.douyin_links import extract_douyin_video_url

try:
    from ttl_cache import TTLCache
    from rate_limit import RateLimitMiddleware
except ImportError:
    from backend.ttl_cache import TTLCache
    from backend.rate_limit import RateLimitMiddleware

load_dotenv()

TIKHUB_TOKEN = os.getenv("TIKHUB_TOKEN", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
DEEPSEEK_FAST_MODEL = os.getenv("DEEPSEEK_FAST_MODEL", "deepseek-v4-flash")
DEEPSEEK_REASONING_MODEL = os.getenv("DEEPSEEK_REASONING_MODEL", "deepseek-v4-pro")
DASHSCOPE_ASR_MODEL = os.getenv("DASHSCOPE_ASR_MODEL", "paraformer-v2")
DASHSCOPE_ASR_SAMPLE_RATE = int(os.getenv("DASHSCOPE_ASR_SAMPLE_RATE", "16000"))
DASHSCOPE_ASR_WAIT_TIMEOUT = int(os.getenv("DASHSCOPE_ASR_WAIT_TIMEOUT", "120"))
DASHSCOPE_BASE_URL = os.getenv("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
# 旧的 qwen3-vl-flash 已被阿里云下线（返回 404 Model not exist）
DASHSCOPE_VL_MODEL = os.getenv("DASHSCOPE_VL_MODEL", "qwen3.8-flash")
MEDIA_FETCH_ORDER = os.getenv("MEDIA_FETCH_ORDER", "tikhub,upload")

# 关键帧多模态：默认开启，可在 .env 设 ENABLE_KEYFRAMES=0 关闭
ENABLE_KEYFRAMES = os.getenv("ENABLE_KEYFRAMES", "1") not in ("0", "false", "False", "")
KEYFRAME_INTERVAL = int(os.getenv("KEYFRAME_INTERVAL", "5"))
KEYFRAME_MAX = int(os.getenv("KEYFRAME_MAX", os.getenv("MAX_KEYFRAMES", "8")))
KEYFRAME_SAMPLE_LIMIT = int(os.getenv("KEYFRAME_SAMPLE_LIMIT", "120"))
KEYFRAME_PER_MIN = int(os.getenv("KEYFRAME_PER_MIN", "2"))
KEYFRAME_HARD_CAP = int(os.getenv("KEYFRAME_HARD_CAP", "15"))
KEYFRAME_PHASH_THRESHOLD = int(os.getenv("KEYFRAME_PHASH_THRESHOLD", "8"))
# VL 解读是网络请求，并发越高越快 —— 这个值只给 _describe_frames_parallel 用。
KEYFRAME_WORKERS = int(os.getenv("KEYFRAME_WORKERS", "16"))
# 抽帧是本地 CPU/磁盘活，和 VL 相反：并发高了 ffmpeg 互相抢资源、集体超时被丢帧。
# 实测同一条 76s 视频抽 10 帧：并发10 只活 1 帧(5.2s)，并发3 全活(3.9s)，串行全活(5.5s)。
KEYFRAME_GRAB_WORKERS = int(os.getenv("KEYFRAME_GRAB_WORKERS", "3"))
# 超时只在异常时起作用，给足余量；太小会让慢机器静默丢帧（正常一帧约 0.5s）。
KEYFRAME_FFMPEG_TIMEOUT = int(os.getenv("KEYFRAME_FFMPEG_TIMEOUT", "20"))
KEYFRAME_GRAB_RETRIES = int(os.getenv("KEYFRAME_GRAB_RETRIES", "1"))
# 转写少于这么多字，视为几乎没有口播
MIN_SPEECH_CHARS = 20
KEYFRAME_OCR_FALLBACK = os.getenv("KEYFRAME_OCR_FALLBACK", "0") in ("1", "true", "True")
MAX_KEYFRAMES = KEYFRAME_MAX


app = FastAPI(title="FitProof API")
# 允许哪些前端域名调用：部署时在 .env 设 ALLOWED_ORIGINS=http://你的IP,https://你的域名（逗号分隔）。
# 不设时放开给所有来源（本地开发方便）；前端不用 cookie，所以不开 allow_credentials。
_allowed_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
# 限流放在 CORS 之后添加 → 在外层先执行；被限流的请求不会进到任何模型调用
app.add_middleware(RateLimitMiddleware)

# 知识库目录接口独立在 knowledge.py，这里只挂载
from knowledge import router as knowledge_router  # noqa: E402
from contrib import router as contrib_router  # noqa: E402

app.include_router(knowledge_router)
app.include_router(contrib_router)


@app.on_event("startup")
def warm_evidence_embedding_model() -> None:
    try:
        evidence_store.search("预热", top_k=1)
        print("[startup] 证据库 embedding 预热完成")
    except Exception as e:
        print(f"[startup] 证据库 embedding 预热失败: {e}")


# ---------------------------------------------------------------------------
# Lazy singletons
# ---------------------------------------------------------------------------
_whisper_model = None
_llm_client = None
_dashscope_vl_client = None
_ocr_engine = None


def get_whisper_model():
    global _whisper_model
    if _whisper_model is None:
        import whisper
        _whisper_model = whisper.load_model("base")
    return _whisper_model


def get_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR()
    return _ocr_engine


def get_llm_client() -> OpenAI:
    global _llm_client
    if _llm_client is None:
        _llm_client = OpenAI(
            api_key=DEEPSEEK_API_KEY,
            base_url=DEEPSEEK_BASE_URL,
            # 重试统一由 llm_chat 负责；两层都重试会相乘，服务卡住时最长要等十几分钟
            max_retries=0,
            timeout=60,
        )
    return _llm_client


def get_dashscope_vl_client() -> OpenAI:
    global _dashscope_vl_client
    if _dashscope_vl_client is None:
        api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("关键帧视觉解读需要设置 DASHSCOPE_API_KEY")
        _dashscope_vl_client = OpenAI(
            api_key=api_key,
            base_url=os.getenv("DASHSCOPE_BASE_URL", DASHSCOPE_BASE_URL),
            max_retries=2,
            timeout=45,
        )
    return _dashscope_vl_client


# 注意：deepseek-v4-pro 是「推理模型」，会先消耗 token 做隐藏推理(reasoning_content)，
# 之后才输出 content。max_tokens 给太小会导致 content 为空（finish_reason=length），
# 因此所有调用都要给足额度（推理预算 + 答案预算）。
# 用户取消分析后，后台线程停不下来，但可以不再发起新的付费调用。
_cancel_flag: ContextVar[threading.Event | None] = ContextVar("cancel_flag", default=None)


class RequestCancelled(BaseException):
    """继承 BaseException：流程里到处是「失败就换个办法」的 except Exception，取消不能被它们接住。"""


def stop_if_cancelled() -> None:
    """放在每个付费调用前面。"""
    flag = _cancel_flag.get()
    if flag is not None and flag.is_set():
        raise RequestCancelled()


async def run_until_disconnect(request: Request, func, *args):
    """在线程里执行 func；期间用户断开（点了取消或关了页面）就通知它停下。"""
    async def wait_for_disconnect():
        # 不能轮询 request.is_disconnected()：隔着限流中间件，它永远返回 False
        while (await request.receive())["type"] != "http.disconnect":
            pass

    flag = threading.Event()
    token = _cancel_flag.set(flag)
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    _cancel_flag.reset(token)
    watcher = asyncio.create_task(wait_for_disconnect())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if task.done() or watcher.exception():
            return await task
    finally:
        watcher.cancel()
    flag.set()
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    print("[analyze] 用户已取消，不再继续分析")
    raise HTTPException(status_code=499, detail="已取消")


def llm_chat(
    prompt: str,
    max_tokens: int = 8192,
    json_mode: bool = False,
    retries: int = 3,
    model: str | None = None,
) -> str:
    client = get_llm_client()
    kwargs = {
        "model": model or DEEPSEEK_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.3,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    last_err = None
    for attempt in range(retries):
        stop_if_cancelled()
        try:
            resp = client.chat.completions.create(**kwargs)
            return resp.choices[0].message.content or ""
        except Exception as e:
            last_err = e
            print(f"[llm] 第 {attempt + 1}/{retries} 次调用失败: {str(e)[:120]}")
            # 密钥错误、余额不足、参数错误，重试也不会好
            if getattr(e, "status_code", None) in (400, 401, 402, 403, 404, 422):
                break
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"DeepSeek 调用失败（已重试 {retries} 次）: {last_err}")


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class AnalyzeSingleRequest(BaseModel):
    link: str
    topic: str = ""


class VideoRefModel(BaseModel):
    id: int = 1
    time: str


class VerifyClaimRequest(BaseModel):
    claim: str
    topic: str = ""
    video_refs: list[VideoRefModel] = Field(default_factory=list)
    top_k: int = 5


class BuildSingleActionsRequest(BaseModel):
    reference: dict = Field(default_factory=dict)
    topic: str = ""
    claims: list[dict] = Field(default_factory=list)


class ChatMessage(BaseModel):
    role: str
    content: str


class FollowupSingleRequest(BaseModel):
    reference: dict = Field(default_factory=dict)
    topic: str = ""
    claims: list[dict] = Field(default_factory=list)
    question: str
    history: list[ChatMessage] = Field(default_factory=list)


def require_douyin_video_link(value: str) -> str:
    link = extract_douyin_video_url(value)
    if not link:
        raise HTTPException(
            status_code=400,
            detail="这不是具体的抖音视频链接，请粘贴视频分享链接或 /video/数字ID 地址",
        )
    return link


# ---------------------------------------------------------------------------
# Video extraction helpers
# ---------------------------------------------------------------------------
def resolve_url(link: str) -> str:
    match = re.search(r"https?://[^\s]+", link or "")
    if match:
        link = match.group(0)
    if "v.douyin.com" in link:
        try:
            r = retry_on_network_error(lambda: requests.get(link, allow_redirects=True, timeout=30), attempts=3)
            return r.url
        except Exception:
            return link
    return link


def extract_aweme_id(url: str) -> str | None:
    m = re.search(r"/video/(\d+)", url)
    if m:
        return m.group(1)
    m = re.search(r"(\d{6,})", url)
    return m.group(1) if m else None


def music_is_video_voice(detail: dict, duration: float | None) -> bool:
    """「配乐」是不是这条视频自己的声音。

    抖音把音频统一放在 music 字段：作者没配乐时，它就是视频原声；配了歌，它就是那首歌，
    拿去转写只会得到歌词。用了别人的原声时也不是本视频的声音，所以还要核对作者和时长。
    """
    music = detail.get("music") or {}
    if not ((music.get("play_url") or {}).get("uri")) or music.get("is_original_sound") is False:
        return False
    owner, author = music.get("owner_id"), (detail.get("author") or {}).get("uid")
    if owner and author and str(owner) != str(author):
        return False
    length = music.get("duration")
    return not (length and duration) or abs(float(length) - float(duration)) <= 2


def fetch_video_detail(aweme_id: str) -> dict:
    headers = {"Authorization": f"Bearer {TIKHUB_TOKEN}"}
    params = {"aweme_id": aweme_id}

    def request_detail():
        stop_if_cancelled()
        return requests.get(
            "https://api.tikhub.io/api/v1/douyin/web/fetch_one_video",
            headers=headers,
            params=params,
            timeout=30,
        )

    # 只在没连上时重试；已经连上但等超时的可能计过费，不重发
    resp = retry_on_network_error(request_detail, attempts=3, errors=(requests.ConnectionError,))
    resp.raise_for_status()
    detail = resp.json()["data"]["aweme_detail"]
    title = detail.get("item_title") or detail.get("desc") or "未命名视频"
    description = str(detail.get("desc") or "").strip()
    author_data = detail.get("author") or {}
    author = author_data.get("nickname") or "作者未标注"
    avatar_urls = (author_data.get("avatar_thumb") or {}).get("url_list") or []
    author_avatar_url = next((url for url in avatar_urls if isinstance(url, str) and url.startswith(("http://", "https://"))), None)
    video_obj = detail.get("video", {}) or {}
    video_urls = (video_obj.get("play_addr", {}) or {}).get("url_list") or []
    video_url = video_urls[0] if video_urls else None
    # 抖音详情自带封面图 URL：优先用它做卡1封面，就不必下载整段视频再抽帧
    cover_url = None
    for cover_key in ("origin_cover", "cover", "dynamic_cover"):
        cover_list = (video_obj.get(cover_key) or {}).get("url_list") or []
        cover_url = next((u for u in cover_list if isinstance(u, str) and u.startswith(("http://", "https://"))), None)
        if cover_url:
            break
    duration_raw = (
        detail.get("duration")
        or (detail.get("video", {}) or {}).get("duration")
        or (detail.get("video", {}) or {}).get("duration_ms")
    )
    duration = None
    if isinstance(duration_raw, (int, float)) and duration_raw > 0:
        duration = float(duration_raw) / 1000 if duration_raw > 1000 else float(duration_raw)
    voice_in_music = music_is_video_voice(detail, duration)
    # 不是原声就直接转写视频本身（云端识别支持视频地址）；连视频地址都没有时才勉强用配乐
    use_video_track = not voice_in_music and bool(video_url)
    audio_url = video_url if use_video_track else ((detail.get("music") or {}).get("play_url") or {}).get("uri")
    published_at = None
    try:
        created_at = float(detail.get("create_time"))
        if created_at > 0:
            published_at = datetime.fromtimestamp(created_at, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return {
        "title": title,
        "description": description,
        "author": author,
        "author_avatar_url": author_avatar_url,
        "audio_url": audio_url,
        "audio_is_video": use_video_track,
        "background_music": not voice_in_music,
        "video_url": video_url,
        "cover_url": cover_url,
        "duration": duration,
        "published_at": published_at,
    }


def fetch_media_tikhub(link: str) -> dict:
    """主获取层：保留 TikHub URL 获取逻辑。"""
    full_url = resolve_url(link)
    aweme_id = extract_aweme_id(full_url)
    if not aweme_id:
        raise ValueError(f"无法从链接提取视频ID: {link}")
    detail = fetch_video_detail(aweme_id)
    detail["source"] = "tikhub"
    detail["cleanup_paths"] = []
    return detail


def fetch_media_upload_placeholder(link: str) -> dict:
    raise RuntimeError("文件上传获取层尚未接入")


def extract_audio_from_video(video_path: str) -> str:
    """用 ffmpeg 从本地视频抽出单声道音频，供 ASR 使用。返回临时音频路径。"""
    fd, audio_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    cmd = [
        "ffmpeg", "-y",
        "-i", video_path,
        "-vn",
        "-ar", str(DASHSCOPE_ASR_SAMPLE_RATE),
        "-ac", "1",
        audio_path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired as exc:
        remove_file_quietly(audio_path)
        raise RuntimeError("从上传视频提取音频超时") from exc
    if proc.returncode != 0:
        lines = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        reason = lines[-1].strip() if lines else f"ffmpeg 退出码 {proc.returncode}"
        remove_file_quietly(audio_path)
        raise RuntimeError(f"从上传视频提取音频失败: {reason[:200]}")
    return audio_path


def probe_video_duration(video_path: str) -> float | None:
    """用 ffprobe 读取视频时长（秒）。失败返回 None，不阻断主流程。"""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", video_path],
            capture_output=True, timeout=30,
        )
        val = (out.stdout or b"").decode("utf-8", "replace").strip()
        return float(val) if val else None
    except Exception:
        return None


def fetch_media_upload(video_path: str, title: str | None = None) -> dict:
    """本地上传获取层：把已落盘的视频文件包装成与 TikHub 同结构的 media dict。
    下游 transcribe()/grab_frame() 本就支持本地路径，故管线其余部分零改动。"""
    audio_path = extract_audio_from_video(video_path)
    return {
        "author": "本地上传",
        "author_avatar_url": None,
        "title": (title or os.path.basename(video_path) or "本地视频").strip(),
        "url": "",
        "audio_path": audio_path,
        "video_path": video_path,
        "duration": probe_video_duration(video_path),
        "published_at": None,
        "source": "upload",
        # 音频是临时抽取的，视频是上传落盘的，用完都交给上层 finally 清理
        "cleanup_paths": [audio_path, video_path],
    }


def fetch_media(link: str) -> dict:
    """统一媒体获取接口：TikHub → 文件上传占位。"""
    fetchers = {
        "tikhub": fetch_media_tikhub,
        "upload": fetch_media_upload_placeholder,
        "file": fetch_media_upload_placeholder,
    }
    errors = []
    order = os.getenv("MEDIA_FETCH_ORDER", MEDIA_FETCH_ORDER)
    for name in [item.strip() for item in order.split(",") if item.strip()]:
        fetcher = fetchers.get(name)
        if not fetcher:
            continue
        try:
            media = fetcher(link)
            print(f"[media] {name} 获取成功")
            return media
        except Exception as e:
            reason = f"{name}: {str(e)[:200]}"
            errors.append(reason)
            print(f"[media] {name} 获取失败，切换下一个: {str(e)[:200]}")
    raise RuntimeError("所有媒体获取方式均失败：" + " | ".join(errors))


BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://www.douyin.com/",
}


def http_get_retry(url: str, retries: int = 4, timeout: int = 60, min_bytes: int = 0) -> bytes:
    """抖音 CDN 偶发 SSL EOF / 连接重置 / 限流短响应，带重试和浏览器 UA 重新下载。
    min_bytes>0 时，小于该大小的响应视为限流/错误页，触发重试。"""
    last_err = None
    for attempt in range(retries):
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=timeout)
            r.raise_for_status()
            size = len(r.content)
            if size >= min_bytes and size > 0:
                return r.content
            last_err = ValueError(f"响应过小（{size} bytes，疑似限流），重试")
            print(f"[download] 第 {attempt + 1}/{retries} 次：{last_err}")
        except Exception as e:
            last_err = e
            print(f"[download] 第 {attempt + 1}/{retries} 次失败: {str(e)[:120]}")
    raise RuntimeError(f"下载失败（已重试 {retries} 次）: {last_err}")


def download_mp3(audio_url: str) -> str:
    # 真实语音音频通常 > 100KB；限流时 CDN 会返回很短的 200 响应导致转写为空
    content = http_get_retry(audio_url, min_bytes=50_000)
    print(f"[download] mp3 大小 {round(len(content) / 1024, 1)}KB")
    fd, path = tempfile.mkstemp(suffix=".mp3")
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    return path


def download_video(video_url: str) -> str:
    # 抖音视频 CDN 对 ffmpeg Range seek 很敏感；完整下载后本地 seek 更稳
    content = http_get_retry(video_url, min_bytes=100_000)
    print(f"[download] video 大小 {round(len(content) / 1024 / 1024, 2)}MB")
    fd, path = tempfile.mkstemp(suffix=".mp4")
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    return path


def fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


def build_media_timeline(segments: list[dict] | None, keyframes: list[dict] | None) -> str:
    """将口播与画面文字按时间交错渲染为统一时间线。"""
    events = []
    for segment in segments or []:
        text = str(segment.get("text") or "").strip()
        start = segment.get("start")
        if not text or not isinstance(start, (int, float)):
            continue
        events.append((float(start), 0, f"[{fmt_time(start)}] 口播：{text}"))
    for keyframe in keyframes or []:
        text = str(keyframe.get("screen_text") or "").strip()
        timestamp = keyframe.get("time")
        if not text or not isinstance(timestamp, (int, float)):
            continue
        events.append((float(timestamp), 1, f"[{fmt_time(timestamp)}] 画面：{text}"))
    events.sort(key=lambda event: (event[0], event[1]))
    return "\n".join(event[2] for event in events)


def get_asr_provider() -> str:
    return (os.getenv("ASR_PROVIDER", "local") or "local").strip().lower()


def transcribe(path: str, audio_url: str | None = None) -> tuple[str, list[dict]]:
    provider = get_asr_provider()
    if provider == "local":
        return transcribe_local(path)
    if provider == "dashscope":
        return transcribe_dashscope(path, audio_url=audio_url)
    raise RuntimeError(f"未知 ASR_PROVIDER={provider!r}，请设为 local 或 dashscope")


def transcribe_local(path: str) -> tuple[str, list[dict]]:
    model = get_whisper_model()
    result = model.transcribe(path, language="zh")
    text = (result.get("text") or "").strip()
    segments = [
        {"start": float(s["start"]), "text": (s.get("text") or "").strip()}
        for s in result.get("segments", [])
    ]
    return text, segments


def transcribe_dashscope(path: str, audio_url: str | None = None) -> tuple[str, list[dict]]:
    api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("ASR_PROVIDER=dashscope 时必须设置 DASHSCOPE_API_KEY")

    try:
        from dashscope.audio.asr import Transcription
    except ImportError as exc:
        raise RuntimeError("缺少 dashscope 依赖，请先安装 requirements.txt") from exc

    last_err: Exception | None = None
    if audio_url:
        try:
            print("[asr] dashscope 录音文件识别：URL 直传")
            return _transcribe_dashscope_recorded(Transcription, [audio_url], api_key)
        except Exception as exc:
            last_err = exc
            print(f"[asr] dashscope URL 直传失败，准备回退: {str(exc)[:200]}")

    if path and os.path.exists(path):
        try:
            # 云端读不到本机路径，必须先传到 DashScope 的临时存储（48 小时后自动删除）
            print("[asr] dashscope 录音文件识别：上传本地音频")
            return _transcribe_dashscope_recorded(Transcription, [_upload_audio_to_dashscope(path, api_key)], api_key)
        except Exception as exc:
            print(f"[asr] dashscope 本地文件转写失败，回退 local Whisper: {str(exc)[:200]}")
            try:
                return transcribe_local(path)
            except ImportError:
                # 没装 Whisper：报出真正的原因，而不是「缺少 whisper」
                raise RuntimeError(f"DashScope ASR 失败: {exc}") from exc

    if last_err:
        raise RuntimeError(f"DashScope ASR 失败且无本地音频可回退: {last_err}") from last_err
    raise RuntimeError("DashScope ASR 需要 audio_url 或本地音频路径")


def _upload_audio_to_dashscope(path: str, api_key: str) -> str:
    from dashscope.utils.oss_utils import OssUtils

    file_url, _certificate = OssUtils.upload(
        model=os.getenv("DASHSCOPE_ASR_MODEL", DASHSCOPE_ASR_MODEL), file_path=path, api_key=api_key
    )
    return file_url


def retry_on_network_error(action, attempts: int = 4, errors=(requests.ConnectionError, requests.Timeout)):
    """断网抖动时重试同一个查询。只用于查询，不用于会重复计费的提交。"""
    for attempt in range(attempts):
        try:
            return action()
        except errors as exc:
            if attempt == attempts - 1:
                raise
            print(f"[network] 第 {attempt + 1}/{attempts} 次失败，重试: {str(exc)[:120]}")
            time.sleep(2 ** attempt)


def _transcribe_dashscope_recorded(Transcription: Any, file_urls: list[str], api_key: str) -> tuple[str, list[dict]]:
    extra = {}
    if any(url.startswith("oss://") for url in file_urls):
        extra["headers"] = {"X-DashScope-OssResourceResolve": "enable"}
    stop_if_cancelled()
    task = Transcription.async_call(
        model=os.getenv("DASHSCOPE_ASR_MODEL", DASHSCOPE_ASR_MODEL),
        file_urls=file_urls,
        api_key=api_key,
        language_hints=["zh", "en"],
        timestamp_alignment_enabled=True,
        **extra,
    )
    _raise_for_dashscope_response(task, "提交")
    # 任务已经提交并计费，断网时接着查同一个任务，不要整条作废
    result = retry_on_network_error(lambda: Transcription.wait(
        task,
        api_key=api_key,
        wait_timeout=int(os.getenv("DASHSCOPE_ASR_WAIT_TIMEOUT", str(DASHSCOPE_ASR_WAIT_TIMEOUT))),
    ))
    _raise_for_dashscope_response(result, "轮询")
    payload = _dashscope_transcription_payload(result)
    text, segments = _extract_dashscope_text_and_segments(payload)
    if not text:
        # 纯音乐或静音的视频就是没有口播，不是出错
        print("[asr] 没有识别到人声")
        return "", []
    return text, segments


# 云端用「失败」表示「没听到人说话」
ASR_NO_SPEECH_CODES = {"SUCCESS_WITH_NO_VALID_FRAGMENT", "ASR_RESPONSE_HAVE_NO_WORDS"}


def _raise_for_dashscope_response(response: Any, stage: str) -> None:
    status_code = getattr(response, "status_code", None)
    if status_code not in (None, 200, "200"):
        message = getattr(response, "message", "") or getattr(response, "error_message", "") or str(response)
        raise RuntimeError(f"DashScope ASR {stage}失败: {message}")


def _dashscope_transcription_payload(result: Any) -> Any:
    plain = _object_to_plain(result)
    output = plain.get("output", plain) if isinstance(plain, dict) else plain
    if isinstance(output, dict):
        results = output.get("results")
        if isinstance(results, list):
            payloads = []
            errors = []
            no_speech = False
            for item in results:
                if not isinstance(item, dict):
                    continue
                status = str(item.get("subtask_status") or item.get("status") or "").upper()
                if item.get("code") in ASR_NO_SPEECH_CODES:
                    no_speech = True
                    continue
                if status and status not in ("SUCCEEDED", "SUCCESS"):
                    errors.append(" ".join(str(item[k]) for k in ("code", "message", "error_message") if item.get(k)) or status)
                    continue
                url = item.get("transcription_url") or item.get("url")
                if url:
                    resp = retry_on_network_error(lambda: requests.get(url, timeout=30))
                    resp.raise_for_status()
                    payloads.extend(_normalize_dashscope_transcripts(resp.json()))
            if payloads:
                return {"transcripts": payloads}
            if errors:
                raise RuntimeError(f"DashScope 子任务失败: {'; '.join(str(e) for e in errors)}")
            if no_speech:
                return {"transcripts": []}
        if output.get("transcription_url"):
            resp = retry_on_network_error(lambda: requests.get(output["transcription_url"], timeout=30))
            resp.raise_for_status()
            return resp.json()
    return output


def _normalize_dashscope_transcripts(payload: Any) -> list[dict]:
    plain = _object_to_plain(payload)
    if isinstance(plain, dict):
        transcripts = plain.get("transcripts")
        if isinstance(transcripts, list):
            return [item for item in transcripts if isinstance(item, dict)]
        sentences = plain.get("sentences")
        if isinstance(sentences, list):
            return [plain]
    if isinstance(plain, list):
        return [item for item in plain if isinstance(item, dict)]
    return []


def _object_to_plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_object_to_plain(item) for item in value]
    if isinstance(value, tuple):
        return [_object_to_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _object_to_plain(v) for k, v in value.items()}
    if hasattr(value, "to_dict"):
        return _object_to_plain(value.to_dict())
    if hasattr(value, "__dict__"):
        return _object_to_plain(vars(value))
    return str(value)


def _extract_dashscope_text_and_segments(payload: Any) -> tuple[str, list[dict]]:
    plain = _object_to_plain(payload)
    sentence_items = _find_sentence_items(plain)
    segments = [_dashscope_sentence_to_segment(item) for item in sentence_items]
    segments = [segment for segment in segments if segment["text"]]
    text = "".join(segment["text"] for segment in segments).strip()
    if text:
        return text, segments
    return _find_text_value(plain).strip(), []


def _find_sentence_items(value: Any) -> list[Any]:
    if isinstance(value, list):
        if any(isinstance(item, dict) and _find_text_value(item) and _has_time_key(item) for item in value):
            return value
        items: list[Any] = []
        for item in value:
            items.extend(_find_sentence_items(item))
        return items
    if isinstance(value, dict):
        for key in ("sentences", "sentence", "sentence_list", "segments"):
            nested = value.get(key)
            if isinstance(nested, list):
                return nested
        for nested in value.values():
            items = _find_sentence_items(nested)
            if items:
                return items
    return []


def _has_time_key(value: dict) -> bool:
    return any(key in value for key in ("begin_time", "start_time", "start", "begin"))


def _dashscope_sentence_to_segment(item: Any) -> dict:
    plain = _object_to_plain(item)
    text = _find_text_value(plain).strip()
    start = 0.0
    if isinstance(plain, dict):
        for key in ("begin_time", "start_time", "start", "begin"):
            if key in plain:
                start = _dashscope_time_to_seconds(plain[key], key)
                break
    return {"start": start, "text": text}


def _find_text_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_find_text_value(item) for item in value)
    if isinstance(value, dict):
        for key in ("text", "sentence", "transcription", "result"):
            nested = value.get(key)
            if isinstance(nested, str) and nested.strip():
                return nested
        for nested in value.values():
            text = _find_text_value(nested)
            if text.strip():
                return text
    return ""


def _dashscope_time_to_seconds(value: Any, key: str = "") -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0
    if "time" in key or numeric > 100:
        return numeric / 1000.0
    return numeric


def clean_transcript(raw_text: str) -> str:
    prompt = (
        "将以下语音转录文本加上标点、去除明显口头语、纠正错别字。\n"
        "要求：不改变原意，不总结，不删减任何观点，只输出修正后的文本。\n\n"
        f"{raw_text}"
    )
    try:
        # 清洗是机械的加标点/纠错，用快模型即可（不用推理模型，省一半时间）
        cleaned = llm_chat(prompt, max_tokens=8192, model=DEEPSEEK_FAST_MODEL).strip()
        # 长视频可能被截断：去口头语不会少掉四成内容，少太多就用原文，别丢掉后半段的说法
        return cleaned if len(cleaned) >= len(raw_text) * 0.6 else raw_text
    except Exception as e:
        print(f"[clean] 清洗失败，退回原始转写: {str(e)[:120]}")
        return raw_text


# ---------------------------------------------------------------------------
# 关键帧多模态：定时采样 → HTTP Range 抽帧 → pHash 去重 → Qwen-VL 解读
# ---------------------------------------------------------------------------
def estimate_video_duration(segments: list[dict] | None = None, duration: float | None = None) -> float:
    if isinstance(duration, (int, float)) and duration > 0:
        return float(duration)
    starts = []
    for s in segments or []:
        for key in ("end", "start"):
            value = s.get(key)
            if isinstance(value, (int, float)):
                starts.append(float(value))
                break
    return max(starts) if starts else float(KEYFRAME_SAMPLE_LIMIT)


def keyframe_budget(duration: float | None) -> int:
    duration_sec = max(0.0, float(duration or 0))
    return max(1, min(KEYFRAME_HARD_CAP, KEYFRAME_MAX + KEYFRAME_PER_MIN * int(duration_sec // 60)))


def dense_keyframe_budget(duration: float | None) -> int:
    """靠字幕讲内容的视频，字幕两三秒一换，要抽得更密；仍受总上限约束。"""
    return max(keyframe_budget(duration), min(KEYFRAME_HARD_CAP, int(float(duration or 0) / 2.5)))


def pick_keyframe_times(
    segments: list[dict] | None,
    interval: int | None = None,
    sample_limit: int | None = None,
    duration: float | None = None,
    dense: bool = False,
) -> list[dict]:
    """在全片时长内均匀采样；抽帧失败由调用方按 best-effort 处理。"""
    duration_sec = estimate_video_duration(segments, duration=duration)
    if duration_sec <= 0:
        return []
    target = dense_keyframe_budget(duration_sec) if dense else keyframe_budget(duration_sec)
    times = [duration_sec * (i + 0.5) / target for i in range(target)]
    print(f"[keyframe] 定时采样 {len(times)} 个时间点: {times}")
    return [{"time": t} for t in times]


def grab_frame(video_url: str, t: int) -> str | None:
    """用 ffmpeg 从本地视频或 URL 按时间点抽单帧。"""
    fd, path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    ffmpeg_timeout = max(2, int(os.getenv("KEYFRAME_FFMPEG_TIMEOUT", str(KEYFRAME_FFMPEG_TIMEOUT))))
    is_remote = re.match(r"https?://", video_url or "") is not None
    if is_remote:
        cmd = [
            "ffmpeg", "-y",
            "-headers", f"User-Agent: {BROWSER_HEADERS['User-Agent']}\r\nReferer: https://www.douyin.com/\r\n",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-ss", str(t),
            "-rw_timeout", str(ffmpeg_timeout * 1_000_000),
            "-i", video_url,
            "-frames:v", "1",
            path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(t),
            "-i", video_url,
            "-frames:v", "1",
            path,
        ]
    retries = max(1, int(os.getenv("KEYFRAME_GRAB_RETRIES", str(KEYFRAME_GRAB_RETRIES))))
    for attempt in range(retries):
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=ffmpeg_timeout)
            if proc.returncode != 0:
                # 以前这里不看 returncode/stderr，抽帧全失败也只打一行没信息的日志，
                # 导致画面线整条静默失效很久没被发现。
                lines = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
                reason = lines[-1].strip() if lines else f"ffmpeg 退出码 {proc.returncode}"
                print(f"[keyframe] 抽帧失败 t={t} (第{attempt + 1}次): {reason[:160]}")
        except subprocess.TimeoutExpired:
            remove_file_quietly(path)
            print(
                f"[keyframe] 抽帧超时 t={t} (第{attempt + 1}次)：ffmpeg 超过 {ffmpeg_timeout}s 未返回。"
                f"并发过高会让 ffmpeg 互相抢资源集体超时，见 KEYFRAME_GRAB_WORKERS"
            )
        except Exception as e:
            remove_file_quietly(path)
            print(f"[keyframe] 抽帧失败 t={t} (第{attempt + 1}次): {str(e)[:120]}")
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
    remove_file_quietly(path)
    return None


def remove_file_quietly(path: str | None) -> None:
    if not path:
        return
    try:
        if os.path.isdir(path):
            os.rmdir(path)
        else:
            os.remove(path)
    except OSError:
        pass


def image_phash(path: str) -> int:
    """计算 64-bit pHash。失败交给上层 best-effort 跳过该帧。"""
    from PIL import Image
    import numpy as np

    with Image.open(path) as img:
        gray = img.convert("L").resize((32, 32))
        pixels = np.asarray(gray, dtype=float)
    n = 32
    k = 8
    x = np.arange(n)
    u = np.arange(k).reshape(-1, 1)
    basis = np.cos(((2 * x + 1) * u * np.pi) / (2 * n))
    basis[0, :] *= 1 / np.sqrt(2)
    dct = (basis @ pixels @ basis.T) / 4
    low = dct[:8, :8].flatten()
    median = float(np.median(low[1:]))
    bits = low > median
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return value


def phash_distance(a: int, b: int) -> int:
    return int((a ^ b).bit_count())


def _is_none_visual_description(text: str) -> bool:
    normalized = re.sub(r"[\s。.!！,，；;：:]+", "", (text or "").strip())
    return normalized in {"", "无", "沒有", "没有", "无关"}


def _image_data_url(path: str) -> str:
    with open(path, "rb") as f:
        payload = base64.b64encode(f.read()).decode("ascii")
    return f"data:image/jpeg;base64,{payload}"


def describe_frame(path: str) -> str:
    """用 Qwen-VL 解读单帧；无关画面按提示返回“无”。"""
    stop_if_cancelled()
    client = get_dashscope_vl_client()
    prompt = (
        "描述这帧里与健康说法相关的信息——文字/表格数据/图表趋势/动作示范；"
        "画面上有字幕或标注时，先逐字抄下来，再用一句话描述画面；"
        "只写画面里看得到的，不解释、不评价、不补充功效；"
        "若只是人脸、转场、与健康无关，只回“无”。"
    )
    resp = client.chat.completions.create(
        model=os.getenv("DASHSCOPE_VL_MODEL", DASHSCOPE_VL_MODEL),
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": _image_data_url(path)}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        temperature=0.1,
        max_tokens=1024,
        extra_body={"enable_thinking": False},
    )
    return (resp.choices[0].message.content or "").strip()


def ocr_image(path: str) -> str:
    ocr = get_ocr()
    res, _ = ocr(path)
    if not res:
        return ""
    return " ".join(line[1] for line in res).strip()


def _grab_frames_parallel(video_url: str, picks: list[dict]) -> list[dict]:
    if not picks:
        return []
    workers = min(KEYFRAME_GRAB_WORKERS, max(1, len(picks)))

    def one(pick: dict) -> dict | None:
        t = int(pick["time"])
        fp = grab_frame(video_url, t)
        if not fp:
            print(f"[keyframe] t={t}s 抽帧失败，跳过")
            return None
        return {"time": t, "path": fp}

    frames = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, p) for p in picks]
        for future in as_completed(futures):
            try:
                frame = future.result()
                if frame:
                    frames.append(frame)
            except Exception as e:
                print(f"[keyframe] 并行抽帧失败: {e}")
    return sorted(frames, key=lambda item: item["time"])


def dedupe_frames_by_phash(frames: list[dict], threshold: int | None = None) -> list[dict]:
    threshold = KEYFRAME_PHASH_THRESHOLD if threshold is None else int(threshold)
    deduped = []
    last_hash: int | None = None
    for frame in frames:
        try:
            current_hash = image_phash(frame["path"])
        except Exception as e:
            print(f"[keyframe] t={frame['time']}s pHash 失败，跳过: {e}")
            remove_file_quietly(frame.get("path"))
            continue
        if last_hash is not None and phash_distance(last_hash, current_hash) <= threshold:
            print(f"[keyframe] t={frame['time']}s 与上一帧相似，合并")
            remove_file_quietly(frame.get("path"))
            continue
        frame["phash"] = current_hash
        deduped.append(frame)
        last_hash = current_hash
    return deduped


def encode_frame_image(path: str) -> str | None:
    try:
        import io
        from PIL import Image

        with Image.open(path) as source:
            image = source.convert("RGB")
            if image.width > 480:
                height = max(1, round(image.height * 480 / image.width))
                image = image.resize((480, height), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=55, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"
    except Exception as e:
        print(f"[keyframe] 图片压缩编码失败，保留文字结果: {str(e)[:160]}")
        return None


def _poster_only_keyframe(frames: list[dict]) -> list[dict]:
    """不做视觉解读时，仍留一帧中间帧当封面图（零 API 成本，不含画面描述）。"""
    if not frames:
        return []
    frame = frames[len(frames) // 2]
    image = encode_frame_image(frame["path"])
    if not image:
        return []
    return [{"time": frame["time"], "image": image, "screen_text": ""}]


def _describe_frames_parallel(frames: list[dict]) -> list[dict]:
    if not frames:
        return []
    workers = min(KEYFRAME_WORKERS, max(1, len(frames)))

    failures: list[str] = []

    def one(frame: dict) -> dict | None:
        try:
            text = describe_frame(frame["path"])
        except Exception as e:
            print(f"[keyframe] t={frame['time']}s 视觉解读失败，跳过: {e}")
            failures.append(str(e))
            if not KEYFRAME_OCR_FALLBACK:
                return None
            try:
                text = ocr_image(frame["path"])
            except Exception as ocr_exc:
                print(f"[keyframe] t={frame['time']}s OCR 兜底失败，跳过: {ocr_exc}")
                return None
        if _is_none_visual_description(text):
            return None
        result = {"time": frame["time"], "screen_text": text}
        image = encode_frame_image(frame["path"])
        if image:
            result["image"] = image
        return result

    out = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # 新线程默认拿不到取消标记，要连同上下文一起带过去
        futures = [pool.submit(copy_context().run, one, frame) for frame in frames]
        for future in as_completed(futures):
            try:
                item = future.result()
                if item:
                    out.append(item)
            except Exception as e:
                print(f"[keyframe] 并行视觉解读失败: {e}")
    if failures and len(failures) == len(frames):
        print(f"[keyframe] 全部 {len(frames)} 帧都解读失败，请检查 DASHSCOPE_VL_MODEL 和密钥: {failures[0][:200]}")
    return sorted(out, key=lambda item: item["time"])


def route_video_content(
    media: dict,
    clean_text: str,
    keyframes: list[dict] | None = None,
) -> dict:
    """Route a video using grounded title, transcript, and optional visual evidence."""
    prompt = build_content_route_prompt(media, clean_text, keyframes)
    source_text = "\n".join(
        [
            str(media.get("title") or ""),
            str(media.get("description") or ""),
            clean_text,
            *[str(item.get("screen_text") or "") for item in (keyframes or [])],
        ]
    )
    for attempt in range(2):
        raw = llm_chat(prompt, max_tokens=8192, json_mode=True, model=DEEPSEEK_FAST_MODEL)
        try:
            return normalize_content_route(parse_json_loose(raw), source_text)
        except ContentRoutingError as exc:
            # 偶发的格式错误再问一次就好，不值得让整条视频失败
            if attempt == 1:
                raise
            print(f"[content-route] 返回不合规，重试一次: {exc}")
    raise AssertionError("unreachable")


def route_video_metadata(media: dict) -> dict | None:
    """Conservatively stop obvious non-health media before ASR; fail open."""
    deterministic = metadata_precheck(media)
    if deterministic is not None:
        return deterministic
    if str(media.get("source") or "").lower() == "upload":
        return None
    source_text = "\n".join(
        str(media.get(key) or "") for key in ("title", "description", "category")
    )
    if not source_text.strip():
        return None
    try:
        raw = llm_chat(
            build_metadata_route_prompt(media),
            max_tokens=8192,
            json_mode=True,
            model=DEEPSEEK_FAST_MODEL,
        )
        return normalize_metadata_route(parse_json_loose(raw), source_text)
    except Exception as exc:
        print(f"[metadata-route] 无法可靠提前判断，进入深度路由: {str(exc)[:160]}")
        return None


def sample_keyframes(
    video_ref: str,
    segments: list[dict] | None = None,
    *,
    duration: float | None = None,
    max_frames: int | None = None,
    phash_threshold: int | None = None,
    dense: bool = False,
) -> list[dict]:
    """仅做定时采样、抽帧和去重；调用方负责视觉解读与清理临时帧。"""
    duration_sec = estimate_video_duration(segments or [], duration=duration)
    if max_frames is None:
        max_frames = dense_keyframe_budget(duration_sec) if dense else keyframe_budget(duration_sec)
    max_frames = max(1, int(max_frames))
    picks = pick_keyframe_times(segments or [], duration=duration, dense=dense)
    grabbed = _grab_frames_parallel(video_ref, picks)
    deduped_all = dedupe_frames_by_phash(grabbed, threshold=phash_threshold)
    deduped = deduped_all[:max_frames]
    for frame in deduped_all[max_frames:]:
        remove_file_quietly(frame.get("path"))
    print(f"[keyframe] 抽到 {len(grabbed)} 帧，去重后保留 {len(deduped)} 帧")
    return deduped


def extract_keyframes(
    video_url: str,
    segments: list[dict] | None = None,
    *,
    duration: float | None = None,
    max_frames: int | None = None,
    phash_threshold: int | None = None,
) -> list[dict]:
    """完整关键帧流程，best-effort：任何环节失败都跳过、不阻断主分析。"""
    deduped = sample_keyframes(
        video_url,
        segments,
        duration=duration,
        max_frames=max_frames,
        phash_threshold=phash_threshold,
    )
    print(f"[keyframe] 开始视觉解读 {len(deduped)} 帧")
    try:
        return _describe_frames_parallel(deduped)
    finally:
        for frame in deduped:
            remove_file_quietly(frame.get("path"))


def extract_one_video(index: int, link: str, media: dict | None = None) -> dict:
    """同步阻塞流程，外层用 asyncio.to_thread 包裹。返回视频文本结构。
    传入 media 时跳过链接获取层（供本地上传等已备好媒体的场景复用同一条管线）。"""
    if media is None:
        full_url = resolve_url(link)
        media = fetch_media(link)
    else:
        full_url = media.get("url") or link or ""

    def fetch_audio_file() -> str:
        if not media.get("audio_is_video"):
            return download_mp3(media["audio_url"])
        video_path = download_video(media["audio_url"])
        try:
            return extract_audio_from_video(video_path)
        finally:
            remove_file_quietly(video_path)

    def run_audio_line() -> tuple[str, list[dict], str]:
        mp3_path = ""
        audio_path = media.get("audio_path")
        audio_url = media.get("audio_url")
        if audio_path:
            raw, segs = transcribe(audio_path)
        elif get_asr_provider() == "dashscope" and audio_url:
            try:
                raw, segs = transcribe("", audio_url=audio_url)
            except Exception as e:
                print(f"[asr] URL 直传失败，下载音频后重试/回退: {str(e)[:200]}")
                mp3_path = fetch_audio_file()
                try:
                    raw, segs = transcribe(mp3_path)
                finally:
                    remove_file_quietly(mp3_path)
        elif audio_url:
            mp3_path = fetch_audio_file()
            try:
                raw, segs = transcribe(mp3_path)
            finally:
                remove_file_quietly(mp3_path)
        else:
            raise RuntimeError("媒体获取结果缺少 audio_path/audio_url")
        print(f"[extract] 视频{index} 转写 raw_text={len(raw)} 字 segments={len(segs)} 段")
        # 云 ASR 返回的文本已带标点、已干净，跳过清洗省 ~20s；本地 Whisper 才需要清洗
        if not raw:
            cleaned = ""
        elif get_asr_provider() == "dashscope":
            cleaned = raw
            print(f"[extract] 视频{index} 云ASR文本已干净，跳过清洗")
        else:
            cleaned = clean_transcript(raw)
            print(f"[extract] 视频{index} 清洗后 clean_text={len(cleaned)} 字")
        return cleaned, segs, raw

    def grab_and_sample(dense: bool) -> list[dict]:
        """下载/定位视频并抽帧去重。仅在确实需要画面（视觉解读，或无现成封面兜底）时才调。"""
        video_ref = media.get("video_path")
        temp_video_path = ""
        try:
            if not video_ref:
                video_url = media.get("video_url")
                if not video_url:
                    return []
                temp_video_path = download_video(video_url)
                video_ref = temp_video_path
            duration_segment = [{"start": float(media["duration"])}] if media.get("duration") else []
            return sample_keyframes(video_ref, duration_segment, **({"dense": True} if dense else {}))
        except Exception as e:
            print(f"[keyframe] 视频 {index} 抽帧流程失败: {e}")
            return []
        finally:
            if temp_video_path:
                remove_file_quietly(temp_video_path)

    def build_keyframes(need_visual: bool, dense: bool = False) -> list[dict]:
        if not ENABLE_KEYFRAMES:
            return []

        # 只要封面、且 TikHub 有现成封面：直接用其 URL，零下载零抽帧（最快路径）
        if not need_visual and media.get("cover_url"):
            print(f"[keyframe] 视频 {index} 用现成封面 URL，跳过视频下载与抽帧")
            return [{"time": 0, "image": media["cover_url"], "screen_text": ""}]

        # 需要视觉解读，或无现成封面需回退抽帧：才下载/抽帧
        deduped_frames = grab_and_sample(dense)
        if not deduped_frames:
            return []
        try:
            if need_visual:
                return _describe_frames_parallel(deduped_frames)
            kf = _poster_only_keyframe(deduped_frames)
            print(f"[keyframe] 视频 {index} 无现成封面，抽一帧兜底做封面（不解读），保留 {len(kf)} 帧")
            return kf
        finally:
            for frame in deduped_frames:
                remove_file_quietly(frame.get("path"))

    clean_text = ""
    segments: list[dict] = []
    raw_text = ""
    keyframes: list[dict] = []
    content_route: dict | None = None
    visual_missing = False
    try:
        content_route = route_video_metadata(media)
        if content_route is None:
            # 配了音乐或几乎没人说话的视频，说法往往只写在字幕里：先看画面，不能只凭标题猜
            if media.get("background_music"):
                with ThreadPoolExecutor(max_workers=1) as pool:  # 听和看同时做，省一半等待
                    visual = pool.submit(copy_context().run, build_keyframes, True, True)
                    clean_text, segments, raw_text = run_audio_line()
                    keyframes = visual.result()
            else:
                clean_text, segments, raw_text = run_audio_line()
                if len(clean_text) < MIN_SPEECH_CHARS:
                    keyframes = build_keyframes(True, dense=True)
            visual_missing = not keyframes and bool(media.get("background_music") or len(clean_text) < MIN_SPEECH_CHARS)
            content_route = route_video_content(media, clean_text, keyframes or None)
            if content_route["decision"] == "inspect_visual":
                if not keyframes:
                    keyframes = build_keyframes(True)
                    if not keyframes:
                        raise ContentRoutingError("内容路由需要画面，但未能提取有效画面")
                    content_route = route_video_content(media, clean_text, keyframes)
                if content_route["decision"] == "inspect_visual":
                    raise ContentRoutingError("查看画面后仍无法判断内容范围")
            elif content_route["decision"] == "continue" and not keyframes:
                keyframes = build_keyframes(False)
        print(
            f"[content-route] 视频 {index} scope={content_route['scope']} "
            f"decision={content_route['decision']}；{content_route['reason']}"
        )
    finally:
        for path in media.get("cleanup_paths") or []:
            remove_file_quietly(path)

    return {
        "id": index,
        "author": media["author"],
        "author_avatar_url": media.get("author_avatar_url"),
        "title": media["title"],
        "url": full_url,
        "clean_text": clean_text,
        "segments": segments,
        "keyframes": keyframes,
        "duration_seconds": media.get("duration"),
        "published_at": media.get("published_at"),
        "content_route": content_route,
        "visual_missing": visual_missing,  # 该看画面却没看到：结果可能不全，不进缓存
    }


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
ANALYSIS_FIELDS = ["one_line_summary", "consensus", "conflicts", "recommendations", "references"]


def parse_json_loose(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
        return None


# 建议的适用分档。前端用它决定卡片配色，取值必须受约束，不能让模型自由发挥。
RECOMMENDATION_TIERS = {"适用参考", "谨慎理解"}
STEP_ICONS = {
    "water", "food", "fruit", "pill", "run", "walk", "bike", "stretch",
    "rest", "sleep", "time", "measure", "carry", "check", "general",
}
SINGLE_ACTION_LEVELS = {"normal", "caution", "urgent"}
# 图标校验集 = 提示词活动词表(STEP_ICONS) ∪ 生活场景词表。二者取并集，
# 避免模型选了合法图标却因不在小子集里被打回 general（图标全变"通用"的根因）。
SINGLE_ACTION_ICONS = STEP_ICONS | {
    "home", "shower", "hairdryer", "bandage", "tub", "doctor",
    "stop", "thermometer", "hospital", "elliptical", "firstAid",
    "glucose", "jog", "snack", "toast",
}


def normalize_single_actions(items: Any) -> list[dict]:
    """Normalize model-provided single-video actions without deriving content."""
    if not isinstance(items, list):
        return []
    normalized: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        condition = str(item.get("condition") or "").strip()
        if not condition:
            continue
        steps: list[dict[str, str]] = []
        raw_steps = item.get("steps")
        if isinstance(raw_steps, list):
            for raw_step in raw_steps:
                if not isinstance(raw_step, dict):
                    continue
                title = str(raw_step.get("title") or "").strip()
                if not title:
                    continue
                icon = str(raw_step.get("icon") or "").strip()
                steps.append({
                    "title": title,
                    "note": str(raw_step.get("note") or "").strip(),
                    "icon": icon if icon in SINGLE_ACTION_ICONS else "general",
                })
                if len(steps) == 3:
                    break
        claim_indices = []
        for value in item.get("claim_indices") if isinstance(item.get("claim_indices"), list) else []:
            if isinstance(value, int) and value >= 0:
                claim_indices.append(value)
        if not claim_indices:
            continue
        evidence_ids = [str(value).strip() for value in item.get("evidence_ids") if str(value).strip()] if isinstance(item.get("evidence_ids"), list) else []
        level = str(item.get("level") or "").strip()
        normalized.append({
            "level": level if level in SINGLE_ACTION_LEVELS else "caution",
            "condition": condition,
            "steps": steps,
            "caution": str(item.get("caution") or "").strip(),
            "claim_indices": claim_indices,
            "evidence_ids": evidence_ids,
        })
        if len(normalized) == 3:
            break
    return normalized


# ---------------------------------------------------------------------------
# Single-video claim extraction + RAG verification
# ---------------------------------------------------------------------------
CLAIM_SIGNALS = {"疑似夸大", "有条件", "较公认", "有争议"}
# 说法配图的语义标签白名单。前端拿这个词查 public/claim-icons/{icon}.webp。
# 模型只需从这里选一个「这条说法在讲什么东西」，不在白名单内一律回落 general。
# 只表示名词主体，不含好坏判断（判断由 signal 和核验负责）。
CLAIM_ICONS = {
    # 食物饮品
    "egg", "milk", "meat", "veggie", "grain", "oil-salt-sugar", "water", "tea-coffee", "alcohol",
    # 医疗健康
    "pill", "vaccine", "lab-report", "blood-pressure", "blood-sugar", "heart", "supplement",
    # 人群
    "pregnancy", "baby", "elderly", "cancer",
    # 身体部位
    "skin", "hair", "eye", "teeth", "stomach", "bone-joint",
    # 症状不适
    "headache", "fever-cold", "pain", "immunity", "mood",
    # 生活行为
    "exercise", "sleep", "weight", "bath",
    # 兜底
    "general",
}
VERIFY_FIELDS = ["verdict", "risk_level", "confidence", "strength", "correction", "cited_evidence_ids"]
CLAIM_ORIGIN_TYPES = {
    "traditional",
    "outdated_science",
    "concept_confusion",
    "overgeneralized",
    "commercial",
}
CLAIM_ORIGIN_FORBIDDEN_PATTERN = re.compile(
    r"[0-9０-９]|doi|https?://|《|》|研究|论文|机构|协会|委员会|大学|医院|研究所",
    re.IGNORECASE,
)


def video_to_claim_prompt(topic: str, video: dict) -> str:
    timeline = build_media_timeline(video.get("segments"), video.get("keyframes")) or "  无可用时间线内容"
    return f"""你是 FitProof 的健康短视频信息拆解助手。请从单条视频中拆出最多 5 条「可核验主张」，视频里有几条就写几条，不要凑数。
较公认的说法也要列出，不能只挑刺；目标是让用户选择自己最想核验的一条。

【话题】
{topic or "健康信息"}

【视频信息】
作者：{video.get('author', '')}
标题：{video.get('title', '')}
整体转写：{video.get('clean_text', '')}

【按时间轴交错的转写与画面】
（画面是音频未必读出的补充，请一并参考）
{timeline}

要求：
1. 每条 claim 尽量保留视频原话或接近原话，不要改写成学术结论；只写视频说过的内容，不替它补充或引申，也不要在括号里加注解。
   claim 必须是视频自己的观点。视频在反驳某个说法时，写它的观点（如「断食三天并不能排毒」），不要把它反对的说法当成它的主张。
   转写是机器听写的，同音错字要按上下文改对（如「皮脂醇」应为「皮质醇」、「一周一到两天」在讲减重速度时应为「一周一到两斤」）；混入的背景音乐歌词要忽略。
   个人经历、口味和价格感受不能核验，不要列；同一条里不要塞两三个不同的观点，挑最值得核验的一个写。
2. video_refs 标出该主张在上面时间轴里出现的时间，格式 {{"id":1,"time":"0:12"}}；只出现在标题里、时间轴上没有的，video_refs 写 []，不要猜时间。
3. signal 只能从 ["疑似夸大","有条件","较公认","有争议"] 中选择。
4. why 用一句话说明为什么值得核验。
5. icon 表示「这条说法主要在讲什么东西」，只能从下面清单里选一个，拿不准就填 general：
   egg(蛋) milk(奶) meat(肉禽鱼) veggie(蔬菜水果) grain(米面主食) oil-salt-sugar(油盐糖)
   water(水/饮料) tea-coffee(茶/咖啡) alcohol(酒) pill(药丸/吃药) vaccine(打针/疫苗)
   lab-report(化验单/指标报告) blood-pressure(血压) blood-sugar(血糖) heart(心脏/心血管)
   supplement(保健品/补剂) pregnancy(孕产) baby(婴幼儿) elderly(中老年) cancer(癌症/肿瘤)
   skin(皮肤/美白祛痘) hair(头发/脱发) eye(眼睛/视力) teeth(牙齿/口腔)
   stomach(肠胃/消化) bone-joint(骨骼/关节) headache(头痛) fever-cold(感冒/发烧)
   pain(疼痛/酸痛) immunity(免疫力/抵抗力) mood(情绪/压力/焦虑)
   exercise(运动/健身) sleep(睡眠) weight(体重/减肥) bath(洗澡/洗头/清洁)
   general(其它/通用)
   icon 只表示话题对象，不代表好坏。
6. 只输出 JSON，不输出解释。

JSON 格式：
{{"claims":[
  {{"claim":"主张原话","video_refs":[{{"id":1,"time":"0:12"}}],"signal":"较公认","icon":"egg","why":"为什么值得核验"}}
]}}"""


def clock_to_seconds(value: str) -> int | None:
    parts = value.split(":")
    if not 2 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


def normalize_claims(data: dict, duration: float | None = None) -> list[dict]:
    claims = data.get("claims", [])
    if not isinstance(claims, list):
        return []
    normalized = []
    for item in claims[:5]:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()
        if not claim:
            continue
        refs = item.get("video_refs") or []
        good_refs = []
        if isinstance(refs, list):
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                time_value = str(ref.get("time") or "").strip()
                seconds = clock_to_seconds(time_value)
                if time_value and duration and (seconds is None or seconds > duration + 1):
                    continue  # 比视频还长的时间点是编的，点过去也打不开
                if time_value:
                    # 模型有时写成 "视频1"，取其中的数字，别让一个编号格式毁掉整条视频
                    digits = re.sub(r"\D", "", str(ref.get("id") or ""))
                    good_refs.append({"id": int(digits or 1), "time": time_value})
        signal = str(item.get("signal") or "").strip()
        if signal not in CLAIM_SIGNALS:
            signal = "有条件"
        # 白名单校验：模型迟早会自创一个词，不在清单内一律回落 general
        icon = str(item.get("icon") or "").strip().lower()
        if icon not in CLAIM_ICONS:
            icon = "general"
        normalized.append({
            "claim": claim,
            "video_refs": good_refs,
            "signal": signal,
            "icon": icon,
            "why": str(item.get("why") or "").strip(),
        })
    return normalized


def video_reference(video: dict) -> dict:
    return {
        "id": video.get("id", 1),
        "author": video.get("author", ""),
        "author_avatar_url": video.get("author_avatar_url"),
        "title": video.get("title", ""),
        "url": video.get("url", ""),
        "duration_seconds": video.get("duration_seconds"),
        "published_at": video.get("published_at"),
    }


def extract_claims_from_video(video: dict, topic: str = "") -> dict:
    prompt = video_to_claim_prompt(topic, video)
    raw = llm_chat(prompt, max_tokens=8192, json_mode=True, model=DEEPSEEK_FAST_MODEL)
    data = parse_json_loose(raw) or {}
    claims = normalize_claims(data, video.get("duration_seconds"))
    if not claims:
        raise HTTPException(status_code=500, detail="AI 未能拆出可核验主张")
    return {
        "reference": video_reference(video),
        "claims": claims,
        "keyframes": video.get("keyframes") or [],
    }


def finish_single_analysis(video: dict, topic: str) -> dict:
    route = video.get("content_route")
    if not isinstance(route, dict):
        raise ContentRoutingError("视频缺少内容路由结果")
    if route.get("decision") == "stop":
        return {
            "status": "rejected",
            "scope": route.get("scope"),
            "reason": route.get("reason") or "该内容不属于健康信息核验范围",
            "matched_text": route.get("quotes") or [],
            "reference": video_reference(video),
        }
    if route.get("decision") != "continue":
        raise ContentRoutingError("视频内容路由尚未完成")
    if not video.get("clean_text") and not any(frame.get("screen_text") for frame in video.get("keyframes") or []):
        raise HTTPException(status_code=502, detail="这条视频里没有识别到口播或画面文字，无法核验")
    result = extract_claims_from_video(video, topic)
    result.update({
        "status": "accepted",
        "scope": route.get("scope"),
        "topic": topic,
    })
    return result


# 检索时多取一些候选，交给相关性判断筛；只取 top_k 会把排在后面但真正对题的挤掉
RELEVANCE_CANDIDATES = 10


def build_relevance_prompt(claim: str, candidates: list[dict]) -> str:
    listed = "\n".join(f"[{i}] {str(item.get('claim') or '')[:500]}" for i, item in enumerate(candidates, 1))
    return f"""判断下面每条资料能不能用来核验这条说法。

说法：{claim}

资料：
{listed}

能用：资料讲的是同一件事（同一种食物、药物、行为或人群，以及同一类健康影响），读了它能对说法的对错、程度或适用条件作出判断，支持或反对都算。
不能用：只是同属一个大话题、只有个别词相同、只能靠联想扯上关系。例如说法讲「泡脚降血压」，讲「减盐降血压」的资料不能用。
说法与健康无关时，全部不能用。

只输出 JSON：{{"relevant":[能用的资料编号]}}，都不能用就输出 {{"relevant":[]}}"""


def filter_relevant_evidence(claim: str, candidates: list[dict]) -> list[dict]:
    """去掉「字面相近但不是一回事」的候选。

    向量分做不到这件事：实测库外说法的最高分（约 0.61）高于库内说法的最低分（约 0.54），
    调阈值只会在误收和漏收之间换。判断失败时原样返回，后面还有「零引用即降级」兜底。
    """
    if not candidates:
        return []
    try:
        # 模型的思考过程也占输出额度，给 1024 时约一成的回答会被截成空的
        raw = llm_chat(build_relevance_prompt(claim, candidates), max_tokens=8192, json_mode=True, model=DEEPSEEK_FAST_MODEL)
        picked = (parse_json_loose(raw) or {})["relevant"]
        keep = {int(re.sub(r"\D", "", str(i)) or 0) for i in picked}
    except Exception as exc:
        print(f"[relevance] 相关性判断失败，保留全部候选: {str(exc)[:160]}")
        return candidates
    return [item for i, item in enumerate(candidates, 1) if i in keep]


def search_evidence_for_claim(claim: str, topic: str = "", top_k: int = 5, on_event=None) -> tuple[list[dict], str, str, list[dict]]:
    """全库结论 → 全库原文，每一级都要过相关性判断，对题才算命中。

    topic 不再用来圈定检索范围：真实视频的话题是固定文案，按它过滤会把绝大多数条目挡在外面。
    """
    trace: list[dict] = []

    def emit(event: dict) -> None:
        trace.append(event)
        if on_event:
            on_event(event)

    levels = (
        ("retrieve_conclusion_all", "检索全库结论", evidence_store.search, "结论"),
        ("retrieve_fulltext_all", "检索全库全文块", evidence_store.search_fulltext, "全文"),
    )
    for step, label, search_fn, tier in levels:
        started = time.perf_counter()
        candidates = search_fn(claim, topic="", top_k=max(top_k, RELEVANCE_CANDIDATES))
        hits = filter_relevant_evidence(claim, candidates)[:top_k]
        emit({
            "step": step,
            "label": label,
            "hit_count": len(hits),
            "ms": round((time.perf_counter() - started) * 1000, 2),
            "tone": "ok" if hits else "miss",
        })
        if hits:
            emit({"step": "retrieval_stop", "label": f"{tier}库命中，无需继续向下检索", "tone": "ok"})
            return hits, "matched", tier, trace
    return [], "not_found", "无", trace


def evidence_source_names(evidence: list[dict]) -> list[str]:
    """命中文献的展示名列表（去重、保序）："机构《文献名》"。用于前端胶囊逐条显示。"""
    names: list[str] = []
    seen: set[tuple[str, str]] = set()
    for item in evidence:
        source_doc = str(item.get("source_doc") or "").strip()
        if not source_doc:
            continue
        org = str(item.get("org") or "").strip()
        key = (org, source_doc)
        if key in seen:
            continue
        seen.add(key)
        quoted_doc = source_doc if source_doc.startswith("《") and source_doc.endswith("》") else f"《{source_doc}》"
        names.append(f"{org}{quoted_doc}" if org else quoted_doc)
    return names


def format_evidence_summary_label(evidence: list[dict]) -> str:
    if not evidence:
        return "未命中已收录权威依据"
    documents = evidence_source_names(evidence)
    if not documents:
        return f"检索到 {len(evidence)} 条相关依据，未提供可展示的文献名"
    # 用「检索到」而非「命中」：这是相似检索找到的候选，是否采信由模型研判。
    # 避免与下游「证据不足/未命中权威依据」的诊断措辞自相矛盾。
    return f"检索到 {len(documents)} 篇相关文献"


def evidence_prompt_block(evidence: list[dict]) -> str:
    if not evidence:
        return "未命中已收录权威依据。以下只能作为 AI 常识判断，必须明确标注这一点，并把 strength/依据强度降为低。"
    lines = []
    for item in evidence:
        is_fulltext = item.get("evidence_tier") == "全文" or str(item.get("id", "")).startswith("F-")
        claim_label = "原文段落" if is_fulltext else "结论"
        strength_label = item.get("strength", "")
        lines.append(
            "\n".join([
                f"证据ID：{item.get('id', '')}",
                f"{claim_label}：{item.get('claim', '')}",
                f"章节：{item.get('section', '')}",
                f"强度：{strength_label}",
                f"来源：{item.get('source_doc', '')} / {item.get('org', '')} / {item.get('year', '')}",
                f"页码：{item.get('page', '')}",
                f"URL：{item.get('url', '')}",
            ])
        )
    return "\n\n".join(lines)


def build_verify_prompt(claim: str, topic: str, evidence: list[dict], video_refs: list[dict] | None = None) -> str:
    allowed_ids = [item.get("id", "") for item in evidence]
    refs_text = json.dumps(video_refs or [], ensure_ascii=False)
    return f"""你是严谨的健康信息核验助手。请核验用户从短视频中选择的一条主张。

【用户选择的主张】
{claim}

【话题】
{topic or "健康信息"}

【视频出处 video_refs】
{refs_text}

【已检索到的真实权威证据】
{evidence_prompt_block(evidence)}

规则：
1. verdict、risk_level、confidence、strength 必须由你基于证据判断后输出，不能依赖关键词模板。
2. 如果有证据，只能引用上方注入的证据ID：{allowed_ids}；cited_evidence_ids 不得出现其它ID。
3. 如果证据ID以 F- 开头，它来自指南全文原文段落，不是已抽取结论；可以引用，但 strength/confidence 不要高于“中”，除非原文段落非常直接。
4. 不得编造指南、论文、年份、DOI 或 URL。证据不足就说证据不足。
5. 如果未命中已收录权威依据，correction 必须包含“未命中已收录权威依据，以下为AI常识判断”，并把 strength 设为“低”。
6. 只输出 JSON，不输出解释。

JSON 格式：
{{
  "verdict": "可信/基本可信/需加条件/证据不足/不建议采纳 等简短判定",
  "risk_level": "低/中/高",
  "confidence": "低/中/高",
  "strength": "低/中/高",
  "correction": "更准确的说法，说明适用边界",
  "cited_evidence_ids": ["证据ID"]
}}"""


def parse_verify_result(raw: str, evidence: list[dict]) -> dict:
    data = parse_json_loose(raw) or {}
    missing = [k for k in VERIFY_FIELDS if k not in data]
    if missing:
        raise HTTPException(status_code=500, detail=f"AI 核验结果缺少字段: {', '.join(missing)}")
    allowed = {item.get("id") for item in evidence}
    cited = data.get("cited_evidence_ids") or []
    if not isinstance(cited, list):
        cited = []
    data["cited_evidence_ids"] = [cid for cid in cited if isinstance(cid, str) and cid in allowed]
    for key in ("verdict", "risk_level", "confidence", "strength", "correction"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise HTTPException(status_code=500, detail="AI 核验结果格式异常，请重试")
    return data


# 同一句说法短时间内被重复核验很常见（热门谣言、用户反复点开），直接复用结果。
# VERIFY_CACHE_TTL=0 可关闭（例如调 prompt 时想每次都真实调用模型）。
VERIFY_CACHE = TTLCache(
    max_items=int(os.getenv("VERIFY_CACHE_MAX", "500")),
    ttl_seconds=float(os.getenv("VERIFY_CACHE_TTL", str(24 * 3600))),
)
CLAIM_ORIGIN_CACHE = TTLCache(max_items=VERIFY_CACHE.max_items, ttl_seconds=VERIFY_CACHE.ttl_seconds)
# 视频分析结果。里面带画面截图，单条可能有几百 KB，所以存得比核验结果少。ANALYSIS_CACHE_TTL=0 可关闭。
ANALYSIS_CACHE = TTLCache(
    max_items=int(os.getenv("ANALYSIS_CACHE_MAX", "50")),
    ttl_seconds=float(os.getenv("ANALYSIS_CACHE_TTL", str(24 * 3600))),
)


_running: dict[tuple, list] = {}  # key -> [锁, 有几个请求在用]
_running_guard = threading.Lock()


@contextmanager
def one_at_a_time(key: tuple):
    """同一件事同时来几个请求时排队做，后来的等前一个做完直接用缓存，不重复付费。"""
    with _running_guard:
        slot = _running.setdefault(key, [threading.Lock(), 0])
        slot[1] += 1
    try:
        with slot[0]:
            yield
    finally:
        with _running_guard:
            slot[1] -= 1
            if not slot[1]:
                del _running[key]


def _normalize_claim_key(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip("。！？!?.，, ")


def verify_cache_key(claim: str, topic: str, top_k: int) -> tuple:
    return (_normalize_claim_key(claim), str(topic or "").strip(), int(top_k))


def should_generate_claim_origin(result: dict) -> bool:
    verdict = str(result.get("verdict") or "").strip()
    risk_level = str(result.get("risk_level") or "").strip()
    if risk_level == "高":
        return True
    return any(keyword in verdict for keyword in ("不建议", "不可信", "夸大", "误导", "证据不足"))


def parse_claim_origin(data: Any) -> dict | None:
    if not isinstance(data, dict):
        return None
    origin_type = str(data.get("type") or "").strip()
    explanation = str(data.get("explanation") or "").strip()
    if origin_type not in CLAIM_ORIGIN_TYPES or not explanation or len(explanation) > 80:
        return None
    if CLAIM_ORIGIN_FORBIDDEN_PATTERN.search(explanation):
        return None
    return {"type": origin_type, "explanation": explanation}


def generate_claim_origin(claim: str, verdict: str, correction: str) -> dict | None:
    cache_key = (_normalize_claim_key(claim), verdict, correction)
    with one_at_a_time(("origin", *cache_key)):
        cached = CLAIM_ORIGIN_CACHE.get(cache_key)
        if cached is not None:
            return cached or None
        try:
            origin = _generate_claim_origin_uncached(claim, verdict, correction)
        except Exception as e:
            print(f"[claim-origin] 生成失败，这次不显示: {str(e)[:160]}")
            return None
        # 「没把握 → 不输出」也是有效结论，缓存成空字典，避免反复重试同一句
        CLAIM_ORIGIN_CACHE.set(cache_key, origin or {})
        return origin


def _generate_claim_origin_uncached(claim: str, verdict: str, correction: str) -> dict | None:
    prompt = f"""你是健康短视频谬误的说法溯源助手。仅从一般常识角度，解释一个不准确说法可能为何流传；这不是权威依据，不能当作事实或引用。

【待解释说法】
{claim}

【核验判定】
{verdict}

【更准确的说法】
{correction}

只能在有把握时输出一个可能成因；没把握时必须输出空字符串。
type 只能从以下五项中选择：traditional、outdated_science、concept_confusion、overgeneralized、commercial。
explanation 必须不超过60个汉字，只解释可能的传播机制，不陈述未经证实的历史事实。

最重要：严禁输出任何年份、日期、数字、研究名称、机构名、论文标题、DOI、URL、书名号或引用标记。不要提及任何研究、论文、机构或具体史实。违反任一项时，宁可输出空字符串。
再次强调：本段不是权威依据；不得伪造来源，不得使用看似可核验的细节。

只输出 JSON：
{{"type":"五选一或空字符串","explanation":"不超过60字，没把握则空字符串"}}"""
    # 校验偏严(禁数字/研究名/机构)，模型偶尔一次踩线被拒 → 重试一次再放弃，减少「有的卡没溯源」
    # 调用失败要抛出去：当成「没把握」缓存起来，这句话一天都不会再有溯源
    for _ in range(2):
        raw = llm_chat(prompt, max_tokens=8192, json_mode=True, model=DEEPSEEK_FAST_MODEL)
        parsed = parse_claim_origin(parse_json_loose(raw))
        if parsed:
            return parsed
    return None


def verify_single_claim(
    claim: str,
    topic: str = "",
    video_refs: list[dict] | None = None,
    top_k: int = 5,
    on_event=None,
    include_claim_origin: bool = True,
) -> dict:
    cache_key = verify_cache_key(claim, topic, top_k)
    with one_at_a_time(cache_key):
        cached = VERIFY_CACHE.get(cache_key)
        if cached is None:
            data = _verify_single_claim_uncached(claim, topic, video_refs, top_k, on_event, include_claim_origin)
            VERIFY_CACHE.set(cache_key, data)
            return data
    cache_event = {"step": "verify_cache_hit", "label": "这条说法近期已核验过，直接复用核验结果", "tone": "ok"}
    summary = next((e for e in cached.get("trace", []) if e.get("step") == "evidence_summary"), None)
    if on_event:
        on_event(cache_event)
        if summary:
            on_event(summary)
    cached["video_refs"] = video_refs or []
    cached["trace"] = [cache_event, *cached.get("trace", [])]
    if include_claim_origin and cached.get("claim_origin") is None and should_generate_claim_origin(cached):
        cached["claim_origin"] = generate_claim_origin(claim, str(cached.get("verdict") or ""), str(cached.get("correction") or ""))
    return cached


def _verify_single_claim_uncached(
    claim: str,
    topic: str,
    video_refs: list[dict] | None,
    top_k: int,
    on_event,
    include_claim_origin: bool,
) -> dict:
    evidence, evidence_status, evidence_tier, trace = search_evidence_for_claim(claim, topic=topic, top_k=top_k, on_event=on_event)
    entries, _ = evidence_store.get_store()._ensure_index()
    # 文献和机构数必须与 /api/knowledge 同源，不能从向量条目的 source_doc 猜测：
    # 同一份文献可能没有可检索结论，或以不同标题进入条目库。
    from knowledge import load_library
    library_stats = load_library()["stats"]
    scale_event = {
        "step": "evidence_library_scale",
        "label": f"当前证据库：{len(entries)} 条依据，{library_stats['docs']} 份文献、{library_stats['orgs']} 家机构",
        "tone": "ok",
    }
    trace.append(scale_event)
    if on_event:
        on_event(scale_event)
    prompt = build_verify_prompt(claim, topic, evidence, video_refs=video_refs)
    model_started = time.perf_counter()
    if on_event:
        on_event({"step": "reasoning_model_start", "label": f"调用推理模型：{DEEPSEEK_REASONING_MODEL}", "tone": "ok"})
    raw = llm_chat(prompt, max_tokens=8192, json_mode=True, model=DEEPSEEK_REASONING_MODEL)
    model_event = {
        "step": "reasoning_model",
        "label": f"调用推理模型：{DEEPSEEK_REASONING_MODEL}",
        "ms": round((time.perf_counter() - model_started) * 1000, 2),
        "tone": "ok",
    }
    trace.append(model_event)
    if on_event:
        on_event(model_event)
    data = parse_verify_result(raw, evidence)
    claim_origin = None
    if include_claim_origin and should_generate_claim_origin(data):
        claim_origin = generate_claim_origin(claim, str(data.get("verdict") or ""), str(data.get("correction") or ""))
    summary_event = {
        "step": "evidence_summary",
        "label": format_evidence_summary_label(evidence),
        "tone": "ok" if evidence else "miss",
        "sources": evidence_source_names(evidence),
    }
    trace.append(summary_event)
    if on_event:
        on_event(summary_event)
    if evidence_status == "matched" and not data["cited_evidence_ids"]:
        # 检索到了但一条都没引用 = 没有依据支撑这个结论，不能再显示「结论库命中」
        evidence_status, evidence_tier = "not_found", "无"
    if evidence_status == "not_found":
        data["strength"] = "低"
        data["cited_evidence_ids"] = []
        downgrade_event = {"step": "downgrade_common_sense", "label": "库中未收录相关权威依据，转为 AI 常识判断", "tone": "warn"}
        trace.append(downgrade_event)
        if on_event:
            on_event(downgrade_event)
    elif evidence_tier == "全文" and str(data.get("strength", "")) == "高":
        data["strength"] = "中"
        downgrade_event = {"step": "downgrade_tier", "label": "仅命中原文段落，依据强度由高降为中", "tone": "warn"}
        trace.append(downgrade_event)
        if on_event:
            on_event(downgrade_event)
    cited_levels = {
        item.get("source_level") or "authority" for item in evidence if item.get("id") in data["cited_evidence_ids"]
    }
    if cited_levels and "authority" not in cited_levels and data.get("strength") != "低":
        data["strength"] = "低"
        level_event = {"step": "downgrade_source", "label": "依据来自科普资料或单项研究，不是指南，依据强度降为低", "tone": "warn"}
        trace.append(level_event)
        if on_event:
            on_event(level_event)
    data.update({
        "claim": claim,
        "topic": topic,
        "video_refs": video_refs or [],
        "evidence_status": evidence_status,
        "evidence_tier": evidence_tier,
        "evidence": evidence,
        "trace": trace,
        "claim_origin": claim_origin,
    })
    return data


def build_single_actions_prompt(req: BuildSingleActionsRequest, verified_claims: list[dict]) -> str:
    """Ask for actions only from already-verified material supplied by the caller."""
    return f"""你是 FitProof 健康信息核验助手。请只根据下面“已完成核验”的内容，生成用户可执行的行动建议。

【视频信息】
{json.dumps(req.reference, ensure_ascii=False)}

【话题】
{req.topic or "健康信息"}

【已完成核验】
{json.dumps(verified_claims, ensure_ascii=False)}

严格规则：
1. 只能使用上方已完成核验的 claim、correction、风险等级与证据；不得使用未核验内容，不得补充猜测性医疗建议。
2. 证据不足、说法之间无法形成具体行动建议时，输出空数组 []；宁可少，不可编。
3. 每条建议必须列出它依据的 claim_indices，索引必须来自上方数据；没有依据索引的建议不得输出。
4. level 只能是 normal（常规可参考）、caution（需要谨慎）、urgent（应停止/就医等高风险提醒）之一。
5. steps 最多 3 条，按先后顺序；每项 title 不超过 10 个字，note 不超过 10 个字。icon 仅表示动作，不表示风险等级，务必选择语义最贴近的图标，不要一律使用 general。icon 只能从以下标签选择：home（居家）、shower（洗澡/冲洗）、hairdryer（吹干/保持干燥）、bandage（护理伤口/包扎）、tub（泡澡）、doctor（咨询医生）、stop（避免/停止）、thermometer（测体温）、hospital（就医）、water（喝水）、food（正餐/进食）、fruit（水果）、pill（服药）、run（跑步）、walk（步行/快走）、bike（骑行）、stretch（拉伸）、rest（休息）、sleep（睡觉）、time（计时/控制时长）、measure（一般测量）、carry（随身携带）、check（检查/核对）、elliptical（椭圆机）、firstAid（急救处理）、glucose（测血糖）、jog（慢跑）、snack（加餐）、toast（面包/吐司）、general（实在无对应图标时才用）。
6. caution 仅写一条最重要边界或身体反应；没有则为空字符串。
7. evidence_ids 只能填写上方已完成核验中已有的证据 ID；没有则为空数组。

只输出 JSON：
{{
  "actions": [
    {{
      "level": "normal",
      "condition": "适合谁/什么情境",
      "steps": [{{"title":"动作","note":"补充说明","icon":"general"}}],
      "caution": "需要注意的边界",
      "claim_indices": [0],
      "evidence_ids": ["E1"]
    }}
  ]
}}"""


def generate_single_actions(req: BuildSingleActionsRequest) -> list[dict]:
    verified_claims: list[dict] = []
    for index, item in enumerate(req.claims):
        if not isinstance(item, dict):
            continue
        correction = str(item.get("correction") or "").strip()
        claim = str(item.get("claim") or "").strip()
        if not claim or not correction:
            continue
        source_index = item.get("claim_index")
        source_index = source_index if isinstance(source_index, int) and source_index >= 0 else index
        verified_claims.append({
            "index": source_index,
            "claim": claim,
            "verdict": str(item.get("verdict") or "").strip(),
            "risk_level": str(item.get("risk_level") or "").strip(),
            "correction": correction,
            "video_refs": item.get("video_refs") if isinstance(item.get("video_refs"), list) else [],
            "cited_evidence_ids": item.get("cited_evidence_ids") if isinstance(item.get("cited_evidence_ids"), list) else [],
        })
    if not verified_claims:
        return []
    raw = llm_chat(build_single_actions_prompt(req, verified_claims), max_tokens=8192, json_mode=True, model=DEEPSEEK_REASONING_MODEL)
    data = parse_json_loose(raw) or {}
    actions = normalize_single_actions(data.get("actions"))
    allowed_indices = {item["index"] for item in verified_claims}
    allowed_evidence = {str(evidence_id) for item in verified_claims for evidence_id in item["cited_evidence_ids"]}
    safe_actions: list[dict] = []
    for action in actions:
        claim_indices = [index for index in action["claim_indices"] if index in allowed_indices]
        if not claim_indices:
            continue
        action["claim_indices"] = claim_indices
        action["evidence_ids"] = [evidence_id for evidence_id in action["evidence_ids"] if evidence_id in allowed_evidence]
        safe_actions.append(action)
    return safe_actions


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True}


# 抖音/字节系图片 CDN 域名白名单：只代理这些来源，避免被当成任意 URL 代理(SSRF)
# 只允许这些域名本身及其子域名（按后缀匹配）。以前用「域名里包含 douyin」判断，
# douyin.任意网站.com 也能通过，等于给所有人开了一个免费代理。
_IMG_PROXY_HOST_SUFFIXES = (
    "douyinpic.com", "douyinvod.com", "douyinstatic.com", "douyincdn.com", "douyin.com", "iesdouyin.com",
    "byteimg.com", "ibyteimg.com", "byteacctimg.com", "bytecdn.cn", "bytedance.com", "pstatp.com",
    "amemv.com", "ixigua.com", "snssdk.com", "zjcdn.com",
)


def is_allowed_image_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in _IMG_PROXY_HOST_SUFFIXES)


# 图片代理的服务器内存缓存：抓过的封面/头像存内存，同一图后续请求秒回。
# 带上限，满了淘汰最旧的，避免吃满内存(200 张小图约几十 MB)。
_IMG_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_IMG_CACHE_MAX = 200


@app.get("/api/img_proxy")
def img_proxy(url: str):
    """代拉抖音封面/头像图，绕过 CDN 防盗链(Referer 校验)，稳定显示。仅限白名单来源。带内存缓存。"""
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="无效图片地址")
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if not is_allowed_image_host(host):
        raise HTTPException(status_code=403, detail="不允许的图片来源")
    cached = _IMG_CACHE.get(url)
    if cached is not None:
        _IMG_CACHE.move_to_end(url)  # 命中即刷新为最近使用
        content, media = cached
        return Response(content=content, media_type=media, headers={"Cache-Control": "public, max-age=86400", "X-Cache": "HIT"})
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": BROWSER_HEADERS["User-Agent"], "Referer": "https://www.douyin.com/"},
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as e:
        print(f"[img_proxy] 获取失败: {str(e)[:160]}")
        raise HTTPException(status_code=502, detail="图片获取失败")
    # 跳转后的最终地址也必须在白名单里；单张图片超过 10MB 不是封面头像，直接拒绝
    if not is_allowed_image_host(urlparse(resp.url).hostname or "") or len(resp.content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=403, detail="不允许的图片来源")
    media = resp.headers.get("Content-Type", "image/jpeg")
    if not media.startswith("image/"):
        media = "image/jpeg"
    _IMG_CACHE[url] = (resp.content, media)
    _IMG_CACHE.move_to_end(url)
    while len(_IMG_CACHE) > _IMG_CACHE_MAX:
        _IMG_CACHE.popitem(last=False)  # 淘汰最旧
    return Response(content=resp.content, media_type=media, headers={"Cache-Control": "public, max-age=86400", "X-Cache": "MISS"})


def analyze_link(link: str, topic: str) -> dict:
    """分析一条抖音链接。同一条视频一天内再次分析，直接用上次的结果，不重复付费。"""
    full_url = resolve_url(link)
    video_id = re.search(r"/video/(\d+)", full_url)
    # 短链接没解析出来时，用链接本身区分，不猜编号，免得拿错别的视频的结果
    cache_key = ("analysis", video_id.group(1) if video_id else full_url, topic)
    with one_at_a_time(cache_key):
        stop_if_cancelled()
        cached = ANALYSIS_CACHE.get(cache_key)
        if cached is not None:
            print("[analyze_single] 这条视频近期已分析过，直接复用结果")
            return cached
        try:
            video = extract_one_video(1, full_url)
        except (HTTPException, ContentRoutingError):
            raise
        except Exception as e:
            print(f"[analyze_single] 视频提取失败: {e}")
            traceback.print_exc()
            raise HTTPException(status_code=502, detail="视频内容提取失败，请检查链接或稍后重试")
        result = finish_single_analysis(video, topic)
        # 「不在核验范围」和没读到画面的结果不存：判断可能有误，要让用户能重试
        if result.get("status") == "accepted" and not video.get("visual_missing"):
            ANALYSIS_CACHE.set(cache_key, result)
        return result


@app.post("/api/analyze_single")
async def analyze_single(req: AnalyzeSingleRequest, request: Request):
    link = require_douyin_video_link(req.link)
    try:
        return await run_until_disconnect(request, analyze_link, link, req.topic)
    except HTTPException:
        raise
    except ContentRoutingError as e:
        print(f"[analyze_single] 内容路由失败: {e}")
        raise HTTPException(status_code=503, detail="暂时无法判断视频是否属于核验范围，请重试")
    except Exception as e:
        print(f"[analyze_single] 主张拆解失败: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="AI 拆解主张失败，请重试")


@app.post("/api/analyze_single_upload")
async def analyze_single_upload(request: Request, topic: str = Form(...), file: UploadFile = File(...)):
    """本地视频上传：与 /api/analyze_single 相同的产物，只是媒体来自上传文件而非链接。"""
    topic = (topic or "").strip()
    if not topic:
        raise HTTPException(status_code=400, detail="请提供话题")

    suffix = os.path.splitext(file.filename or "")[1].lower() or ".mp4"
    if suffix not in (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv", ".ts"):
        raise HTTPException(status_code=400, detail="仅支持常见视频格式（mp4/mov/webm 等）")

    limit_mb = int(os.getenv("UPLOAD_MAX_MB", "200"))
    limit = limit_mb * 1024 * 1024
    fd, tmp_path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    size = 0
    try:
        with open(tmp_path, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise HTTPException(status_code=413, detail=f"文件过大，上限 {limit_mb}MB")
                out.write(chunk)
    except HTTPException:
        remove_file_quietly(tmp_path)
        raise
    except Exception as e:
        remove_file_quietly(tmp_path)
        raise HTTPException(status_code=400, detail=f"文件接收失败: {str(e)[:120]}")
    if size == 0:
        remove_file_quietly(tmp_path)
        raise HTTPException(status_code=400, detail="上传文件为空")

    try:
        # ffmpeg 抽音轨是阻塞操作，放进线程，避免处理上传期间整个后端卡住
        media = await asyncio.to_thread(fetch_media_upload, tmp_path, file.filename)
    except Exception as e:
        remove_file_quietly(tmp_path)
        print(f"[analyze_single_upload] 媒体处理失败: {e}")
        raise HTTPException(status_code=502, detail="上传视频处理失败（服务器需安装 ffmpeg）")

    try:
        # media 已含 cleanup_paths（含上传文件与临时音频），由 extract_one_video 的 finally 统一清理
        video = await run_until_disconnect(request, extract_one_video, 1, "", media)
    except HTTPException:
        raise
    except ContentRoutingError as e:
        print(f"[analyze_single_upload] 内容路由失败: {e}")
        raise HTTPException(status_code=503, detail="暂时无法判断视频是否属于核验范围，请重试")
    except Exception as e:
        print(f"[analyze_single_upload] 视频提取失败: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=502, detail="视频内容提取失败，请重试")

    try:
        return await run_until_disconnect(request, finish_single_analysis, video, topic)
    except HTTPException:
        raise
    except ContentRoutingError as e:
        print(f"[analyze_single_upload] 内容路由结果无效: {e}")
        raise HTTPException(status_code=503, detail="暂时无法判断视频是否属于核验范围，请重试")
    except Exception as e:
        print(f"[analyze_single_upload] 主张拆解失败: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="AI 拆解主张失败，请重试")


@app.post("/api/verify_claim")
async def verify_claim(req: VerifyClaimRequest):
    claim = require_text(req.claim, MAX_CLAIM_CHARS, "请提供要核验的主张", "说法")
    top_k = max(1, min(req.top_k, 10))
    video_refs = [r.model_dump() if hasattr(r, "model_dump") else r.dict() for r in req.video_refs]
    try:
        return await asyncio.to_thread(
            verify_single_claim,
            claim,
            req.topic,
            video_refs,
            top_k,
        )
    except HTTPException:
        raise
    except Exception as e:
        print(f"[verify_claim] 核验失败: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="AI 核验失败，请重试")


@app.post("/api/verify_claim/stream")
async def verify_claim_stream(req: VerifyClaimRequest, request: Request):
    claim = require_text(req.claim, MAX_CLAIM_CHARS, "请提供要核验的主张", "说法")
    top_k = max(1, min(req.top_k, 10))
    video_refs = [r.model_dump() if hasattr(r, "model_dump") else r.dict() for r in req.video_refs]

    async def event_stream():
        loop = asyncio.get_running_loop()
        events: asyncio.Queue[dict] = asyncio.Queue()

        def emit(event: dict):
            loop.call_soon_threadsafe(events.put_nowait, event)

        task = asyncio.create_task(asyncio.to_thread(verify_single_claim, claim, req.topic, video_refs, top_k, emit, False))
        try:
            while not task.done() or not events.empty():
                if await request.is_disconnected():
                    task.cancel()
                    return
                try:
                    event = await asyncio.wait_for(events.get(), timeout=15)
                    yield f"data: {json.dumps({'type': 'step', **event}, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
            result = await task
            yield f"data: {json.dumps({'type': 'result', 'result': result}, ensure_ascii=False)}\n\n"
            if should_generate_claim_origin(result):
                yield f"data: {json.dumps({'type': 'step', 'step': 'claim_origin_start', 'label': '分析说法流传成因', 'tone': 'ok'}, ensure_ascii=False)}\n\n"
                origin = await asyncio.to_thread(generate_claim_origin, claim, str(result.get('verdict') or ''), str(result.get('correction') or ''))
                yield f"data: {json.dumps({'type': 'claim_origin', 'origin': origin}, ensure_ascii=False)}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'claim_origin', 'origin': None}, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            task.cancel()
            raise
        except HTTPException as exc:
            yield f"data: {json.dumps({'type': 'error', 'message': exc.detail}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            print(f"[verify_claim_stream] 核验失败: {exc}")
            yield f"data: {json.dumps({'type': 'error', 'message': 'AI 核验失败，请重试'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/build_single_actions")
async def build_single_actions(req: BuildSingleActionsRequest):
    if not any(isinstance(item, dict) and str(item.get("correction") or "").strip() for item in req.claims):
        return {"actions": []}
    try:
        return {"actions": await asyncio.to_thread(generate_single_actions, req)}
    except Exception as e:
        print(f"[build_single_actions] 生成失败: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="行动建议生成失败，请稍后重试")


MAX_CLAIM_CHARS = 500
MAX_QUESTION_CHARS = 500
MAX_HISTORY_MESSAGES = 12


def require_text(value: str, limit: int, empty_message: str, name: str) -> str:
    text = value.strip()
    if not text:
        raise HTTPException(status_code=400, detail=empty_message)
    if len(text) > limit:
        raise HTTPException(status_code=400, detail=f"{name}太长了，请控制在 {limit} 字以内")
    return text


def build_followup_single_prompt(req: FollowupSingleRequest) -> str:
    recent = req.history[-MAX_HISTORY_MESSAGES:]
    history_text = "\n".join(f"{message.role}: {message.content[:2000]}" for message in recent) or "（暂无）"
    return f"""你是 FitProof 健康核验助手，只围绕用户看的这一条健康视频及其已核验结论答疑。

视频信息：
{json.dumps(req.reference, ensure_ascii=False)}

视频话题：
{req.topic or "（未指定）"}

已核验的说法与结论：
{json.dumps(req.claims, ensure_ascii=False)}

对话历史：
{history_text}

用户问题：
{req.question}

回答要求：
1. 优先依据上面已核验的结论和证据回答，不得改变已有判定或虚构新的核验结果。
2. 若问题超出已核验范围，可以做通俗的名词或常识解释，但必须明确说明这部分没有权威证据支撑、属于常识判断。
3. 绝不编造机构、指南、论文、数据、证据编号或来源；没有依据时要诚实说明。
4. 只有问题与这条视频的健康话题完全无关时，例如天气或股票，才回复：这个问题和当前视频无关哦。
5. 使用简洁、清楚的中文回答。
6. 可适度使用 Markdown 提升可读性：仅用 **加粗** 标出关键结论、用 - 列出要点；不要输出 HTML、表格或复杂标题。"""


@app.post("/api/followup_single")
async def followup_single(req: FollowupSingleRequest):
    req.question = require_text(req.question, MAX_QUESTION_CHARS, "请输入你的问题", "问题")
    prompt = build_followup_single_prompt(req)
    try:
        answer = await asyncio.to_thread(llm_chat, prompt, 8192)
    except Exception as e:
        print(f"[followup_single] 失败: {e}")
        raise HTTPException(status_code=500, detail="追问失败，请重试")
    return {"answer": answer.strip()}


@app.post("/api/followup_single_stream")
async def followup_single_stream(req: FollowupSingleRequest):
    req.question = require_text(req.question, MAX_QUESTION_CHARS, "请输入你的问题", "问题")
    prompt = build_followup_single_prompt(req)

    def event_stream():
        emitted = False
        try:
            # 流式不经过 llm_chat，建立连接失败时由客户端自己重试
            stream = get_llm_client().with_options(max_retries=2).chat.completions.create(
                model=DEEPSEEK_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=8192,
                temperature=0.3,
                stream=True,
            )
            for chunk in stream:
                content = chunk.choices[0].delta.content if chunk.choices else None
                if not content:
                    continue
                emitted = True
                yield f"data: {json.dumps({'type': 'delta', 'content': content}, ensure_ascii=False)}\n\n"
            if emitted:
                yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'error', 'message': 'AI 未返回回答，请重试'}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            print(f"[followup_single_stream] 失败: {exc}")
            yield f"data: {json.dumps({'type': 'error', 'message': '追问失败，请重试'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
