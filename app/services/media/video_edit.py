"""Видеоредактор через ffmpeg (v0.4.69): кроп, замазывание марок, сжатие, разрез.

v0.4.74: обработка КАРТИНОК (photo) тем же пайплайном — is_image_file /
process_image / extract_image_preview. Зоны/кроп — один и тот же
build_filter_chain; качество — IMAGE_QUALITY (JPEG qscale + downscale);
разрез для картинок не имеет смысла и игнорируется.

Страница «Обработка видео» хранит конфиг в posts.processing_config (JSON):
    {
      "crop":        {"left": 0, "right": 0, "top": 0, "bottom": 0},  # пиксели
      "zones":       [{"x": 0.7, "y": 0.05, "w": 0.25, "h": 0.12,
                       "mode": "blur" | "color", "color": "#ffffff"}],  # 0..1 от кадра
      "quality":     "max" | "medium" | "small",
      "split_minutes": 0 | N,        # разрезать на части по N минут (0 = не резать)
      "keep_original": true | false  # что делать с оригом после обработки
    }

Замазывание (watermark removal):
  - blur → split/crop/boxblur/overlay-цепочка (мягкое размытие зоны);
  - color → drawbox:t=fill (белый/чёрный/произвольный цвет).
Зоны задаются в НОРМИРОВАННЫХ координатах (0..1) исходного кадра и применяются
ДО кропа (марка выжжена в исходнике; кроп затем отрезает края).

Порядок фильтров: [замазывание зон] → [кроп] → [downscale сжатия] → сегменты.

ffmpeg/ffprobe ставятся в docker-образ (docker/Dockerfile). В среде без ffmpeg
функции бросают ProcessingError — вызывающий код помечает пост failed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path
from typing import Any

log = logging.getLogger("media.video_edit")

FFMPEG_TIMEOUT_SECONDS = 3600  # 1 час — большие видео + re-encode
FRAME_POSITIONS = (0.10, 0.35, 0.65, 0.90)  # 4 кадра: начало-середина-конец
DEFAULT_FRAME_WIDTH = 640  # ширина JPG-кадра для редактора

# v0.4.75: прогресс ffmpeg для UI («обработано N из M кадров», полоса).
# Ключ — post_id. Обновляется фоновым чтением -progress pipe:1 (см. _run).
_FFMPEG_PROGRESS: dict[int, dict[str, Any]] = {}


def get_ffmpeg_progress(post_id: int) -> dict[str, Any] | None:
    """Текущий прогресс ffmpeg-задачи поста: frame/total_frames/percent/fps…"""
    return _FFMPEG_PROGRESS.get(post_id)


def clear_ffmpeg_progress(post_id: int) -> None:
    """Убирает запись прогресса (вызывается при старте новой задачи и по завершении)."""
    _FFMPEG_PROGRESS.pop(post_id, None)


# v0.4.74: картинки обрабатываются тем же пайплайном (кроп/замазывание зон).
# Анимированные webp/gif сюда НЕ входят: у них есть длительность → их обрабатывает
# видео-пайплайн (extract_frames/process_video), как раньше.
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif"}


def is_image_file(path: str | Path) -> bool:
    """True, если файл — статичная картинка (обрабатывается image-пайплайном)."""
    return Path(path).suffix.lower() in IMAGE_EXTS


class ProcessingError(Exception):
    """Ошибка обработки видео (показывается пользователю на странице обработки)."""


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


async def _drain_progress(
    proc: asyncio.subprocess.Process,
    post_id: int,
    total_duration: float | None,
    total_frames: int | None,
) -> None:
    """Читает key=value строки `ffmpeg -progress pipe:1` и публикует статистику.

    ffmpeg периодически пишет блоки вида:
        frame=123\n fps=45.6\n out_time_us=4920000\n total_size=…\n progress=continue|end
    out_time_us — микросекунды ЗАПИСАННОГО выхода: по ним считаем процент от
    длительности (кадры у нас не у всех кодеков идут равномерно). Читаем до
    EOF — цикл живёт ровно столько, сколько живёт ffmpeg.
    """
    assert proc.stdout is not None
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            break
        line = raw.decode("utf-8", "replace").strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        entry = _FFMPEG_PROGRESS.setdefault(post_id, {})
        if total_frames:
            entry["total_frames"] = total_frames
        if total_duration:
            entry["total_duration"] = round(total_duration, 1)
        try:
            if key == "frame":
                entry["frame"] = int(value)
            elif key == "fps":
                entry["fps"] = round(float(value), 1)
            elif key == "out_time_us" and value not in ("", "N/A"):
                t = int(value) / 1_000_000
                entry["out_time"] = round(t, 1)
                if total_duration:
                    entry["percent"] = min(100.0, round(t / total_duration * 100, 1))
            elif key == "progress" and value == "end":
                entry["percent"] = 100.0
        except (ValueError, TypeError):
            continue


async def _run(
    cmd: list[str],
    *,
    timeout: int,
    progress_key: int | None = None,
    total_duration: float | None = None,
    total_frames: int | None = None,
) -> str:
    """Запускает команду, возвращает stderr при успехе; бросает ProcessingError.

    v0.4.75: progress_key (post_id) — добавить `ffmpeg -progress pipe:1` и
    публиковать статистику в _FFMPEG_PROGRESS (полоса прогресса в UI).
    stdout при этом PIPE и читается фоном (_drain_progress) — иначе ffmpeg
    заблокировался бы на полном pipe-буфере.
    """
    full_cmd = [*cmd, "-progress", "pipe:1"] if progress_key is not None else list(cmd)
    try:
        proc = await asyncio.create_subprocess_exec(
            *full_cmd,
            stdout=asyncio.subprocess.PIPE if progress_key is not None else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        raise ProcessingError(f"Не удалось запустить {full_cmd[0]}: {e}") from e

    # stderr читаем параллельным таском — pipe-буфер не резиновый
    async def _read_stderr() -> bytes:
        assert proc.stderr is not None
        return await proc.stderr.read()

    stderr_task = asyncio.create_task(_read_stderr())
    progress_task = (
        asyncio.create_task(_drain_progress(proc, progress_key, total_duration, total_frames))
        if progress_key is not None
        else None
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except TimeoutError as e:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except TimeoutError:
            pass
        # Забираем хвосты читателей (трубы закрылись после kill) — иначе warning'и
        for t in [stderr_task, *([progress_task] if progress_task else [])]:
            try:
                await asyncio.wait_for(t, timeout=5)
            except (TimeoutError, asyncio.CancelledError):  # noqa: PERF203
                t.cancel()
        raise ProcessingError(f"{full_cmd[0]} превысил таймаут {timeout} сек") from e

    stderr = await stderr_task
    if progress_task is not None:
        try:
            await progress_task
        except Exception as e:  # noqa: BLE001 — прогресс не критичен
            log.debug("progress reader #%s упал: %s", progress_key, e)
    err = (stderr or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        raise ProcessingError(f"{full_cmd[0]} завершился с кодом {proc.returncode}: {err.strip()[-800:]}")
    return err


# ---------------------------------------------------------------------------
# ffprobe / кадры
# ---------------------------------------------------------------------------

async def probe_video(path: str | Path) -> dict[str, Any]:
    """Возвращает {'duration': float, 'width': int, 'height': int} — либо ProcessingError."""
    if not ffmpeg_available():
        raise ProcessingError("ffmpeg/ffprobe недоступны в этом окружении")
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except (OSError, TimeoutError) as e:
        raise ProcessingError(f"ffprobe не ответил: {e}") from e
    if proc.returncode != 0:
        raise ProcessingError("ffprobe не смог прочитать файл (битое видео?)")
    try:
        data = json.loads(out.decode("utf-8", "replace"))
        video_stream = next(s for s in data["streams"] if s.get("codec_type") == "video")
        duration = float(data["format"].get("duration") or video_stream.get("duration") or 0)
        # v0.4.75: fps — для «обработано N из M кадров» (avg_frame_rate: "30000/1001")
        rate_raw = str(
            video_stream.get("avg_frame_rate")
            or video_stream.get("r_frame_rate")
            or "0/1"
        )
        fps = 0.0
        if "/" in rate_raw:
            num, _, den = rate_raw.partition("/")
            try:
                den_f = float(den)
                fps = float(num) / den_f if den_f else 0.0
            except ValueError:
                fps = 0.0
        else:
            try:
                fps = float(rate_raw)
            except ValueError:
                fps = 0.0
        return {
            "duration": max(duration, 0.0),
            "width": int(video_stream.get("width") or 0),
            "height": int(video_stream.get("height") or 0),
            "fps": round(fps, 2),
        }
    except (KeyError, StopIteration, ValueError, TypeError) as e:
        raise ProcessingError(f"Не удалось разобрать метаданные видео: {e}") from e


async def extract_frames(
    src: str | Path,
    out_dir: str | Path,
    *,
    positions: tuple[float, ...] = FRAME_POSITIONS,
    width: int = DEFAULT_FRAME_WIDTH,
) -> list[Path]:
    """Извлекает кадры на заданных долях длительности (0..1) для редактора зон.

    Кадры сохраняются в out_dir/frames_{i}.jpg (затем перезаписываются — кэш).
    Возвращает список путей (пустой, если ffmpeg недоступен — UI покажет уведомление).
    """
    src = Path(src)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    info = await probe_video(src)
    duration = info["duration"]
    if duration <= 0:
        raise ProcessingError("Не удалось определить длительность видео")
    paths: list[Path] = []
    for i, pos in enumerate(positions):
        ts = min(duration * pos, max(duration - 0.1, 0))
        out = out_dir / f"frame_{i}.jpg"
        await _run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{ts:.2f}", "-i", str(src),
                "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2",
                "-q:v", "4", str(out),
            ],
            timeout=120,
        )
        paths.append(out)
    return paths


async def extract_image_preview(
    src: str | Path,
    out_dir: str | Path,
    *,
    width: int = DEFAULT_FRAME_WIDTH,
) -> Path:
    """Превью картинки для редактора зон (v0.4.74): out_dir/frame_0.jpg.

    Уменьшенная копия (scale до width по большей стороне) — редактор грузит её
    как «кадр», зоны рисуются в нормированных координатах и применяются
    к оригиналу. Аналог extract_frames для видео: кэш + то же имя frame_0.jpg.
    """
    src = Path(src)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "frame_0.jpg"
    await _run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(src),
            "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2",
            "-q:v", "4", str(out),
        ],
        timeout=120,
    )
    if not out.is_file() or out.stat().st_size == 0:
        raise ProcessingError("ffmpeg не создал превью картинки (битый файл?)")
    return out


# ---------------------------------------------------------------------------
# Фильтр-цепочка
# ---------------------------------------------------------------------------

def _clamp_zone_px(zx: float, zy: float, zw: float, zh: float, w: int, h: int) -> tuple[int, int, int, int]:
    """Нормированные координаты → пиксели с клампом в границы кадра.

    delogo/boxblur требуют, чтобы зона не выходила за кадр (ffmpeg падает
    «x out of range»), поэтому клампим жёстко.
    """
    x = max(0, min(int(round(zx * w)), w - 1))
    y = max(0, min(int(round(zy * h)), h - 1))
    zw_px = max(2, min(int(round(zw * w)), w - x))
    zh_px = max(2, min(int(round(zh * h)), h - y))
    return x, y, zw_px, zh_px


def _hex_to_ffmpeg_color(color: str) -> str:
    """'#rrggbb' → '0xRRGGBB' (ffmpeg не понимает # в drawbox)."""
    c = (color or "#ffffff").lstrip("#")
    if len(c) != 6:
        return "white"
    return f"0x{c.upper()}"


def _blur_params(w: int, h: int) -> str:
    """Параметры boxblur для зоны w×h px.

    ffmpeg ограничивает радиус половиной стороны входа: если радиус >=
    (сторона / 2) — «Invalid luma_param radius value …» и падение всей
    обработки (реальный лимит: (сторона - 1) // 2). Радиус один и на
    горизонталь, и на вертикаль → работает меньшая сторона зоны. Для тонкой
    полоски марки (~20px) фиксированный радиус 14 валиден не везде (лимит 9).
    chroma-плоскость (yuv420p) вдвое меньше → её лимит ещё строже, считаем
    и её от размеров зоны. Сила размытия компенсируется двойным проходом
    (power=2).
    """
    min_dim = max(2, min(w, h))
    luma_max = (min_dim - 1) // 2
    luma = max(0, min(min_dim // 4, luma_max, 25))
    chroma_min_side = max(1, min_dim // 2)  # yuv420p: chroma-плоскость вдвое меньше
    chroma_max = (chroma_min_side - 1) // 2
    chroma = max(0, min(luma, chroma_max))
    return f"luma_radius={luma}:luma_power=2:chroma_radius={chroma}:chroma_power=2"


def build_filter_chain(
    *,
    width: int,
    height: int,
    crop: dict[str, int] | None,
    zones: list[dict[str, Any]] | None,
    max_height: int | None,
) -> str | None:
    """Собирает -vf фильтр-граф. None = фильтры не нужны (пойдёт stream copy).

    Порядок: замазывание зон (координаты исходника) → кроп → downscale.
    Все координаты заранее переводятся в ПИКСЕЛИ по данным ffprobe (без
    выражений iw/ih внутри фильтров — совместимость со старыми ffmpeg).
    Граф ВСЕГДА заканчивается безымянным выходом (ffmpeg авто-мапит его
    в -map 0:v:0) — помеченные выходы без -map [label] ffmpeg отвергает.
    """
    # --- Собираем зоны ---
    blur_parts: list[tuple[int, int, int, int]] = []
    color_parts: list[str] = []
    for z in zones or []:
        mode = (z.get("mode") or "blur").lower()
        try:
            zx, zy = float(z.get("x", 0)), float(z.get("y", 0))
            zw, zh = float(z.get("w", 0)), float(z.get("h", 0))
        except (TypeError, ValueError):
            continue
        if zw <= 0 or zh <= 0:
            continue
        if mode == "color":
            x, y, w, h = _clamp_zone_px(zx, zy, zw, zh, width, height)
            color = _hex_to_ffmpeg_color(z.get("color"))
            color_parts.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color={color}:t=fill")
        else:
            blur_parts.append(_clamp_zone_px(zx, zy, zw, zh, width, height))

    # --- Хвост: кроп + downscale ---
    tail: list[str] = []
    if crop and any((crop.get(k) or 0) > 0 for k in ("left", "right", "top", "bottom")):
        left = int(crop.get("left") or 0)
        right = int(crop.get("right") or 0)
        top = int(crop.get("top") or 0)
        bottom = int(crop.get("bottom") or 0)
        # Кроп не может съесть весь кадр (мин 16px остаётся).
        w = max(16, width - left - right)
        h = max(16, height - top - bottom)
        x = min(left, width - w)
        y = min(top, height - h)
        tail.append(f"crop={w}:{h}:{x}:{y}")
    if max_height:
        tail.append(f"scale=-2:'min({max_height},ih)'")

    base = "[0:v]"

    # v0.4.74: BUGFIX — ФИЛЬТРГРАФ. После метки входа [0:v] первый фильтр идёт
    # БЕЗ запятой: [0:v]drawbox=... — валидно; [0:v],drawbox=... → ffmpeg
    # «No such filter: ''» → обработка падала. Затрагивало ЛЮБЫЕ конфиги
    # с color-зонами (только drawbox, или drawbox+blur): ведущая запятая была
    # в обеих ветках. Воспроизведено на ffmpeg 7.1 (bash + python subprocess).
    # Работали только blur-зоны-без-color (head = [0:v] без запятой) и
    # кроп/масштаб через tail после overlay.
    # --- Только inline-зоны (drawbox) и/или хвост: простая цепочка ---
    if not blur_parts:
        items = color_parts + tail
        if not items:
            return None
        return base + ",".join(items)

    # --- Есть blur-зоны: split/crop/boxblur/overlay-граф ---
    segments: list[str] = []
    head_items = list(color_parts)
    # head: [0:v]drawbox=...[,drawbox=...] — без ведущей запятой (см. BUGFIX)
    head = base + (",".join(head_items) if head_items else "")
    # Запятая между цепочкой drawbox и split есть ТОЛЬКО когда drawbox есть.
    head_sep = "," if head_items else ""
    segments.append(head + head_sep + f"split={len(blur_parts) + 1}[base]" + "".join(f"[bz{i}]" for i in range(len(blur_parts))))
    cur = "base"
    last_overlay = ""
    for i, (x, y, w, h) in enumerate(blur_parts):
        segments.append(
            f"[bz{i}]crop={w}:{h}:{x}:{y},"
            f"boxblur={_blur_params(w, h)}[blur{i}]"
        )
        if i < len(blur_parts) - 1:
            segments.append(f"[{cur}][blur{i}]overlay={x}:{y}[ov{i}]")
            cur = f"ov{i}"
        else:
            last_overlay = f"[{cur}][blur{i}]overlay={x}:{y}"
    # Финальный выход — безымянный (авто-мап в выходной поток).
    if tail:
        segments.append(last_overlay + "," + ",".join(tail))
    else:
        segments.append(last_overlay)
    return ";".join(segments)


# ---------------------------------------------------------------------------
# Качество
# ---------------------------------------------------------------------------

QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    # Максимальное качество: лёгкое сжатие без потери заметности.
    "max": {"crf": 17, "preset": "medium", "audio": "192k", "max_height": None},
    # «Немного пожать»: визуально почти то же, файл ощутимо меньше.
    "medium": {"crf": 24, "preset": "veryfast", "audio": "128k", "max_height": 1080},
    # «Сильно пожать»: быстро загрузить (700 МБ → ~100 МБ).
    "small": {"crf": 30, "preset": "veryfast", "audio": "96k", "max_height": 720},
}

# v0.4.74: качество для КАРТИНОК. qscale — только для JPEG-выхода
# (2 ≈ без потерь, 7 ≈ заметное сжатие); max_height — downscale как у видео.
IMAGE_QUALITY: dict[str, dict[str, Any]] = {
    "max": {"qscale": 2, "max_height": None},
    "medium": {"qscale": 4, "max_height": 1080},
    "small": {"qscale": 7, "max_height": 720},
}


def normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Валидирует и нормализует конфиг из формы (защита от мусора в JSON)."""
    crop_in = raw.get("crop") or {}

    def _px(v: Any) -> int:
        try:
            return max(0, min(int(float(v)), 4000))
        except (TypeError, ValueError):
            return 0

    zones_raw = raw.get("zones") or []
    zones: list[dict[str, Any]] = []
    for z in zones_raw[:12]:  # разумный предел зон
        try:
            x, y = float(z.get("x")), float(z.get("y"))
            w, h = float(z.get("w")), float(z.get("h"))
        except (TypeError, ValueError):
            continue
        if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1):
            continue
        mode = "color" if str(z.get("mode", "")).lower() == "color" else "blur"
        color = str(z.get("color") or "#ffffff")
        zones.append({"x": x, "y": y, "w": w, "h": h, "mode": mode, "color": color})

    quality = str(raw.get("quality") or "max").lower()
    if quality not in QUALITY_PRESETS:
        quality = "max"
    try:
        split_minutes = max(0, min(int(float(raw.get("split_minutes") or 0)), 600))
    except (TypeError, ValueError):
        split_minutes = 0
    return {
        "crop": {k: _px(crop_in.get(k)) for k in ("left", "right", "top", "bottom")},
        "zones": zones,
        "quality": quality,
        "split_minutes": split_minutes,
        "keep_original": bool(raw.get("keep_original", True)),
    }


# ---------------------------------------------------------------------------
# Основная обработка
# ---------------------------------------------------------------------------

async def process_video(
    src: str | Path,
    config: dict[str, Any],
    *,
    work_dir: str | Path,
    progress_key: int | None = None,
) -> list[Path]:
    """Обрабатывает видео по конфигу. Возвращает список выходных файлов (части).

    - Нет фильтров и quality=max и без split → stream copy (1 файл, быстро).
    - Иначе → re-encode через libx264 (фильтры: замазывание → кроп → downscale).
    - split_minutes > 0 → сегментный вывод из N частей.
    Оригинал НЕ трогается — решение о удалении принимает вызывающий код.

    v0.4.75: progress_key (post_id) — публикация прогресса ffmpeg для UI.
    """
    src = Path(src)
    if not src.is_file():
        raise ProcessingError(f"Исходный файл не найден: {src}")
    cfg = normalize_config(config)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    info = await probe_video(src)
    vf = build_filter_chain(
        width=info["width"],
        height=info["height"],
        crop=cfg["crop"],
        zones=cfg["zones"],
        max_height=QUALITY_PRESETS[cfg["quality"]]["max_height"],
    )
    split_sec = cfg["split_minutes"] * 60
    needs_encode = vf is not None or cfg["quality"] != "max"
    out_pattern = work_dir / "part_%03d.mp4"

    # v0.4.75: длительность/fps → процент и «N из M кадров» в UI.
    # stream copy без фильтров тоже репортит out_time — прогресс будет и там.
    total_duration = info["duration"] or None
    total_frames = None
    if total_duration and info.get("fps"):
        total_frames = max(1, int(round(total_duration * info["fps"])))

    args: list[str] = ["-i", str(src)]
    if vf:
        args += ["-vf", vf, "-map", "0:v:0", "-map", "0:a?"]
    if needs_encode:
        preset = QUALITY_PRESETS[cfg["quality"]]
        args += [
            "-c:v", "libx264", "-preset", preset["preset"], "-crf", str(preset["crf"]),
            "-c:a", "aac", "-b:a", preset["audio"],
            "-movflags", "+faststart",
        ]
    else:
        args += ["-c", "copy"]
    if split_sec > 0:
        args += ["-f", "segment", "-segment_time", str(split_sec), "-reset_timestamps", "1"]
    args += ["-y", str(out_pattern)]

    await _run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", *args],
        timeout=FFMPEG_TIMEOUT_SECONDS,
        progress_key=progress_key,
        total_duration=total_duration,
        total_frames=total_frames,
    )

    outs = sorted(work_dir.glob("part_*.mp4"))
    if not outs:
        raise ProcessingError("ffmpeg не создал выходных файлов")
    for f in outs:
        if f.stat().st_size == 0:
            raise ProcessingError(f"Выходной файл пустой: {f.name}")
    return outs


async def process_image(
    src: str | Path,
    config: dict[str, Any],
    *,
    work_dir: str | Path,
    progress_key: int | None = None,
) -> list[Path]:
    """Обрабатывает КАРТИНКУ по конфигу (v0.4.74). Возвращает [выходной файл].

    Тот же конфиг, что и у видео: zones (замазывание марок) + crop + quality.
    split_minutes игнорируется (у картинки нет длительности). Выходной формат:
    .jpg/.png/.webp — как у исходника (bmp/avif → .jpg: ffmpeg-энкодеры
    надёжнее). Зоны и кроп — общий build_filter_chain; качество —
    IMAGE_QUALITY (JPEG qscale + downscale по max_height).
    Оригинал НЕ трогается — решение о удалении принимает вызывающий код.
    v0.4.75: progress_key принимается для совместимости, но картинки
    обрабатываются мгновенно — прогресс не трекается.
    """
    src = Path(src)
    if not src.is_file():
        raise ProcessingError(f"Исходный файл не найден: {src}")
    cfg = normalize_config(config)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    info = await probe_video(src)  # работает и для картинок: duration=0
    if info["width"] <= 0 or info["height"] <= 0:
        raise ProcessingError("Не удалось определить размеры картинки (битый файл?)")
    if info["duration"] > 0.05:
        raise ProcessingError(
            f"Файл выглядит анимированным (duration={info['duration']:.1f}с) — "
            "обработка картинок не поддерживает анимацию"
        )
    preset = IMAGE_QUALITY[cfg["quality"]]
    vf = build_filter_chain(
        width=info["width"],
        height=info["height"],
        crop=cfg["crop"],
        zones=cfg["zones"],
        max_height=preset["max_height"],
    )

    src_ext = src.suffix.lower()
    out_ext = src_ext if src_ext in (".jpg", ".png", ".webp") else ".jpg"
    out = work_dir / f"part_001{out_ext}"

    args: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src)]
    if vf:
        args += ["-vf", vf]
    args += ["-frames:v", "1"]
    if out_ext == ".jpg":
        args += ["-q:v", str(preset["qscale"])]
    args += [str(out)]

    await _run(args, timeout=300)

    if not out.is_file() or out.stat().st_size == 0:
        raise ProcessingError("ffmpeg не создал выходной файл (битый исходник?)")
    return [out]
