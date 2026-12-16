"""Cheap MP4 extent checks for old archives, followed by stream checks for new media."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

from .engine import DownloadError


def mp4_has_payload(path):
    """Check box boundaries without reading frame data. None means inconclusive."""
    with Path(path).open('rb') as stream:
        length = os.fstat(stream.fileno()).st_size
        offset = 0
        found_movie = found_data = False
        for _ in range(4096):
            if offset == length:
                return found_movie and found_data
            stream.seek(offset)
            header = stream.read(8)
            if len(header) != 8:
                return False
            size, kind = struct.unpack('>I4s', header)
            header_size = 8
            if size == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    return False
                size = int.from_bytes(extended, 'big')
                header_size = 16
            elif size == 0:
                size = length - offset
            if size < header_size or size > length - offset:
                return False
            if size > header_size:
                found_movie |= kind == b'moov'
                found_data |= kind == b'mdat'
            offset += size
        return None  # Long fragmented movies are checked by FFprobe.


def _tracks(path):
    name = 'ffprobe.exe' if os.name == 'nt' else 'ffprobe'
    root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    directory = os.environ.get('VIDEOGRAB_FFMPEG') or root / 'vendor' / 'ffmpeg'
    bundled = Path(directory) / name
    tool = str(bundled) if bundled.is_file() else shutil.which(name)
    if not tool:
        raise DownloadError('找不到 FFprobe，无法确认视频完整性，请恢复软件自带的 FFmpeg 工具',
                            category='filesystem', retryable=False)
    try:
        result = subprocess.run(
            [tool, '-v', 'error', '-protocol_whitelist', 'file,pipe',
             '-show_entries', 'format=format_name:stream=codec_type,codec_name,width,height:stream_disposition=attached_pic',
             '-of', 'json', str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=12,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode == 0:
            return json.loads(result.stdout or b'{}')
    except (ValueError, subprocess.TimeoutExpired):
        pass
    raise DownloadError('无法读取媒体轨道，请重新下载', category='integrity')


def validate_tracks(path, expected_size=None, *, audio_ok=False, audio_only=False, strict_mp4=False):
    path = Path(path)
    actual = path.stat().st_size
    if expected_size and actual != expected_size:
        raise DownloadError(f'媒体大小与作品信息不符（应为 {expected_size:,} 字节，实际 {actual:,} 字节），请重试', category='integrity')
    if strict_mp4 and mp4_has_payload(path) is False:
        raise DownloadError('MP4 文件结构不完整，请重新下载', category='integrity')
    info = _tracks(path)
    streams = [s for s in info.get('streams', []) if s.get('codec_name') not in (None, 'unknown')]
    if not audio_only and any(s.get('codec_type') == 'video' and s.get('width', 0) > 0 and s.get('height', 0) > 0
                              and not s.get('disposition', {}).get('attached_pic') for s in streams):
        return path.suffix.lower()
    if (audio_ok or audio_only) and any(s.get('codec_type') == 'audio' for s in streams):
        fmt = info.get('format', {}).get('format_name', '').split(',')
        if 'mov' in fmt or 'mp4' in fmt: return '.m4a'
        for ext in ('mp3','aac','ogg','wav','flac'):
            if ext in fmt: return '.' + ext
    raise DownloadError('没有读到可播放的音轨' if audio_only else '没有读到可播放的视频轨，请重新下载', category='integrity')


def validate_video(path, expected_size=None):
    return validate_tracks(path, expected_size, strict_mp4=True)


def image_extension(path, expected_size=None):
    from PIL import Image
    path = Path(path)
    if expected_size and path.stat().st_size != expected_size:
        raise DownloadError('图片大小与作品信息不符，请重试', category='integrity')
    types = {'JPEG':'.jpg','PNG':'.png','WEBP':'.webp','GIF':'.gif','AVIF':'.avif','HEIF':'.heic','HEIC':'.heic','BMP':'.bmp'}
    try:
        with Image.open(path) as img:
            ext = types.get(img.format)
            img.verify()
        if ext:
            with Image.open(path) as img:
                img.load()
            return ext
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        pass
    # Some Windows Pillow builds lack HEIF. Only use a recognised image brand.
    with path.open('rb') as stream:
        head = stream.read(32)
    if head[4:8] == b'ftyp' and head[8:12] in (b'heic', b'heix', b'mif1', b'avif', b'avis'):
        if any(s.get('codec_type') == 'video' and s.get('width',0) > 0 for s in _tracks(path).get('streams',[])):
            return '.avif' if b'avif' in head or b'avis' in head else '.heic'
    raise DownloadError('原图内容无法识别或已损坏，请重新下载', category='integrity')
