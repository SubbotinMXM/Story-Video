"""Итоговый взгляд на видеоряд ролика о человеке: перед сборкой, один дешёвый запрос на весь ролик.

Правила people_guard смотрят на происхождение кадра (папка героя, источник), а не на саму картинку. Здесь двенадцать кадров со всего
ролика складываются в одну маленькую картинку, и нейросеть называет номера, где вместо людей город, природа, предметы или космос.
Проверка подстраховочная: не ответила — ролик не держим, строгие правила уже пройдены.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from pathlib import Path

from engine.core.logutil import log
from engine.slides.paths import TIMELINE_NAME

COLS, ROWS = 4, 3
CELL = (200, 130)  # лист 800×390: хватает увидеть, есть ли человек, и стоит как одна маленькая картинка
START = 4  # первые кадры — всегда: там зритель решает, остаться ли
MAX_ALIEN = 4  # из двенадцати: один-два вида или афиши в рассказе о человеке нормальны
FILE = "frames_check.json"
_SYSTEM = "Ты проверяешь монтаж документального ролика о человеке. Отвечаешь только JSON."


def pick(slots: list[dict]) -> list[dict]:
    """Первые кадры ролика и дальше — равномерно до конца."""
    n = COLS * ROWS
    if len(slots) <= n:
        return list(slots)
    rest = n - START
    step = (len(slots) - START) / rest
    return slots[:START] + [slots[START + int(i * step)] for i in range(rest)]


def sheet(run_dir: Path, slots: list[dict]) -> bytes:
    from PIL import Image, ImageDraw, ImageOps

    from engine.slides.ffprobe_util import grab_frame

    out = Image.new("RGB", (COLS * CELL[0], ROWS * CELL[1]), "black")
    draw = ImageDraw.Draw(out)
    for i, slot in enumerate(slots):
        path = run_dir / str(slot.get("path") or "")
        x, y = i % COLS * CELL[0], i // COLS * CELL[1]
        shot = run_dir / f".check_{i}.jpg"
        try:
            if slot.get("kind") == "video":
                path = shot if grab_frame(path, shot, at=1.0, width=400) else path
            with Image.open(path) as im:
                out.paste(ImageOps.contain(im.convert("RGB"), CELL), (x, y))
        except Exception as exc:  # noqa: BLE001 — нет одного кадра: клетка чёрная, это не повод падать
            log(f"Проверка кадров: {path.name} не открылся ({str(exc)[:80]})")
        finally:
            shot.unlink(missing_ok=True)
        draw.rectangle((x, y, x + 24, y + 15), fill="black")
        draw.text((x + 4, y + 2), str(i + 1), fill="yellow")
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def aliens(run_dir: Path, names: list[str], client) -> list[int]:
    """Номера кадров (с 1) без людей. Тот же монтаж второй раз не спрашиваем."""
    raw = json.loads((run_dir / TIMELINE_NAME).read_text(encoding="utf-8"))
    slots = pick([s for s in raw.get("slots") or [] if isinstance(s, dict)])
    if not slots:
        return []
    sig = hashlib.sha1(json.dumps([s.get("path") for s in slots]).encode()).hexdigest()
    saved = run_dir / FILE
    try:
        old = json.loads(saved.read_text(encoding="utf-8"))
        if old.get("sig") == sig:
            return list(old.get("alien") or [])
    except (OSError, ValueError, AttributeError):
        pass
    answer = client.complete_vision(
        label="frames_check", system=_SYSTEM,
        user_text=f"Герои ролика: {', '.join(names[:6])}. На листе {len(slots)} пронумерованных кадров. Назови номера кадров, где "
                  "НЕТ ни одного человека или его портрета, а вместо этого город, здание, природа, космос, предмет, машина или "
                  'абстрактный фон. Чёрные клетки пропусти. Все кадры с людьми — пустой список. Ответ: {"no_people": [номера]}',
        image_b64=base64.b64encode(sheet(run_dir, slots)).decode())
    m = re.search(r"\{.*\}", answer or "", re.S)
    data = json.loads(m.group(0)) if m else {}
    if not isinstance(data.get("no_people"), list):
        raise ValueError("ответ не разобран")
    bad = sorted({int(x) for x in data["no_people"] if str(x).isdigit() and 1 <= int(x) <= len(slots)})
    saved.write_text(json.dumps({"sig": sig, "alien": bad, "paths": [s.get("path") for s in slots]}, ensure_ascii=False), encoding="utf-8")
    return bad


def problem(run_dir: Path, names: list[str], make_client) -> str:
    """Пусто — видеоряд о человеке; иначе — что не так."""
    client = None
    try:
        client = make_client()
        bad = aliens(run_dir, names, client)
    except Exception as exc:  # noqa: BLE001 — подстраховка не должна ронять готовый подбор
        log(f"Проверка кадров: не вышла ({str(exc)[:120]}) — строгие правила уже пройдены, продолжаю")
        return ""
    finally:
        if client is not None:
            client.close()
    log(f"Проверка кадров: без людей {len(bad)} из {COLS * ROWS}" + (f" (№ {', '.join(map(str, bad))})" if bad else ""))
    if len(bad) >= MAX_ALIEN:
        return f"в {len(bad)} кадрах из {COLS * ROWS} проверенных нет людей — виды и предметы вместо героя"
    return ""
