"""Проверка портретов на обложке: у звёзд меняется снимок, у случайных людей — лицо."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from engine.core.logutil import log
from engine.publish.cover_people import SAME_PHOTO
from engine.slides import faces

PORTRAITS_EN = (
    "IDENTITY FIRST. The original thumbnail is the authority for each featured person's appearance. "
    "Even without a name, preserve EACH appearance of each public figure. If the same star appears in a "
    "close-up and a scene, show that same star in BOTH photographs, with the original gaze in each. "
    "Preserve apparent age, facial proportions, hairline, signature hair shape, volume and color, glasses or lack "
    "of them, eyebrows, moustache and beard shape and color. No restyling, rejuvenation, caricature, invented "
    "accessories, lookalikes or blended identities. Match each original gaze, head orientation and framing. "
    "Keep direct eye contact with the camera if present. Never turn people toward each other just for variety. "
    "Take fresh shots with different expressions, shoulder positions and wardrobe. Swapping places is optional. "
    "Keep the original portrait scale, emotional tone, number of subjects and overall composition. Move each "
    "person with their own signature accessories. Do not mix their features, hairstyles or outfits. "
    "These identity rules override any instruction to change the featured faces or hair."
)

CHECK_RU = """Слева образец, справа новый вариант. Сопоставь героев по внешности, а не по местам.
Следуй нумерации центров на образце. В двух рядах сначала верхний ряд слева направо, потом нижний. Для каждого отдельно укажи:
1. same_look — мгновенно узнаваем тот же человек, возраст, черты, форма и объём причёски, цвет волос, усы,
борода, очки. Чужое лицо, двойник, потеря характерной детали, сомнение в сходстве — false.
2. same_gaze — сохранены направление взгляда и подача. Смотрел в камеру анфас — и здесь анфас со взглядом
в объектив. Взгляд в камеру и чуть мимо объектива — одна подача, если при беглом взгляде оба портрета
обращены к зрителю. Явный отвод глаз в сторону, разворот от зрителя или смена стороны — false.
Если на образце взгляд в сторону, сохраняй его. Сравнивай каждого героя с ним самим после перестановки.
3. new_shot — сравни сами портреты после мысленного совмещения лиц. Та же звезда, та же причёска,
анфас, похожая улыбка и взгляд в камеру ожидаемы. Не требуй смены ракурса или эмоции. Достаточно
заметной разницы в выражении глаз, линии улыбки, наклоне головы или светотени на лице.
Если видна та же вырезанная голова со всеми деталями, ставь false: перестановка, перекраска,
новый костюм, надпись или фон сами по себе не меняют снимок. В why кратко укажи решающую деталь, до 15 слов, без пересказа обложки.
Только JSON: {"portraits": [{"where": "где теперь", "why": "черты, куда смотрит на каждом снимке, отличие фото",
"same_look": true/false, "same_gaze": true/false, "new_shot": true/false}]}."""

# Генератор получает и образец, и другое настоящее фото героя — судить только по образцу нельзя (26.12.2026: у
# Мордюковой на образце стрижка, на найденном фото косы, и все варианты с косами браковались как «не та актриса»).
PHOTOS_RU = """. На листе есть НАСТОЯЩИЕ ФОТО тех же героев, программа сама дала их художнику. Внешность звезды
бывает разной, поэтому для same_look причёска, усы, борода, очки, украшения и возраст верны, если они как на ОБРАЗЦЕ ИЛИ как
на НАСТОЯЩЕМ ФОТО этого же человека. Черты лица сверяй с обоими снимками. Чужое лицо, двойник или деталь внешности, которой
нет ни на одном из них, — по-прежнему false. Взгляд и new_shot сравнивай только с ОБРАЗЦОМ. Сами НАСТОЯЩИЕ ФОТО в ответ не
включай"""


ROLES_RU = """Ты проверяешь только роль каждого лица на исходной обложке. Следуй нумерации центров из задания. В двух рядах сначала верхний, потом нижний, внутри ряда слева направо.
star — реальный известный человек. В подборке звёзд не нужно знать точное имя, чтобы отметить звезду.
extra — случайный человек, статист, модель или вымышленный персонаж. Рядом со звездой могут быть обычные люди.
Определяй роль по композиции и действию. Не нужно называть человека или устанавливать личность.
Помощники на краю сцены, поддерживающие главного героя, без отдельного акцента и признаков звезды —
extra, даже если лица плохо видны. Неизвестное имя само по себе не повод для unknown или extra.
В архивном коллаже артисты отдельных кадров — главные герои, даже если в одном снимке двое или трое. Не путай их с фоновыми статистами.
Проверь партнёра в паре отдельно, в том числе в профиле. У него своя роль, даже если в названии одно имя.
Если звезда показана и крупно, и в сцене, отметь КАЖДОЕ её появление как star.
Не приписывай имена по одному лишь упоминанию в тексте или заголовке. При сомнении — unknown.
Только JSON: {"roles": ["star", "extra"]}. Одна роль на каждый указанный портрет, без пропусков."""


def valid_roles(roles, count: int, expected: int) -> bool:
    return (isinstance(roles, list) and len(roles) == count and all(r in ("star", "extra") for r in roles)
            and roles.count("star") >= expected)


def _rows(boxes: list) -> list[list[int]]:
    """Два ряда коллажа разделяет выраженный зазор по высоте. В сцене оставляем порядок по горизонтали."""
    if len(boxes) < 4:
        return []
    centers = [y + h / 2 for x, y, w, h in boxes]
    order = sorted(range(len(boxes)), key=centers.__getitem__)
    gap, split = max((centers[j] - centers[i], k) for k, (i, j) in enumerate(zip(order, order[1:]), 1))
    if min(split, len(order) - split) < 2 or gap < max(h for x, y, w, h in boxes) * 0.65:
        return []
    return [sorted(order[:split]), sorted(order[split:])]


def _boxes(reference: bytes, *, profiles: bool = True) -> list[tuple[int, int, int, int]]:
    boxes = sorted(faces.face_boxes(reference, profiles=profiles), key=lambda b: b[0] + b[2] / 2)
    rows = _rows(boxes)
    return [boxes[i] for row in rows for i in row] if rows else boxes


def order_reference(reference: bytes, vectors: list) -> tuple[list, bool]:
    """Векторы и координаты обязаны нумероваться одинаково на всех этапах."""
    if len(vectors) < 4:
        return vectors, False
    boxes = sorted(faces.face_boxes(reference, profiles=True), key=lambda b: b[0] + b[2] / 2)
    rows = _rows(boxes)
    if not rows or len(boxes) != len(vectors):
        return vectors, False
    return [vectors[i] for row in rows for i in row], True


def illustrated(prompt: str) -> bool:
    """Смотрим только стиль образца из разбора. Плакат на заднем плане фото ничего не меняет."""
    style = prompt.partition("\n")[0].lower()
    if not style.startswith("visual style ") or ":" not in style:
        return False
    style = style.partition(":")[2]
    return (not re.search(r"photo|mixed media|live.action|фото", style)
            and bool(re.search(r"\b(?:illustration|illustrated|drawing|drawn|painting|engraving|caricature|"
                               r"cartoon|comic book|digital art|vector art|graphic novel|"
                               r"(?:political|propaganda) poster)\b", style)))


def artwork_problem(llm, reference: bytes, variant: Path) -> str:
    """На плакатах детектор пропускает профили и принимает силуэты за лица. Сверяем рисунки целиком."""
    from engine.publish import cover

    sheet, layout = cover.contact_sheet(reference, [variant])
    system = """Сравни образец и перерисовку целиком. Подтверди, что это действительно рисунки без
фотопортретов. Проверь всех персонажей, даже в профиль и в тени. Те же узнаваемые исторические лица,
их характерные черты, роли и взаимное расположение должны сохраниться. Условные фигуры и силуэты
сохраняют действие и роль, устанавливать их личность не нужно. Небольшие отличия рисунка допустимы.
Только JSON: {"drawn": true/false, "same_cast": true/false, "why": "кратко"}. При сомнении false."""
    result = cover._ask_image(llm, "cover_portraits", system, layout, sheet)
    if result.get("drawn") is True and result.get("same_cast") is True:
        return ""
    return "не подтверждены стиль рисунка и состав героев — " + str(result.get("why") or "")[:160]


def generation_reference(reference: bytes, roles: list[str], *, replace_head: bool = False) -> bytes:
    """Только для генератора: убираем черты статистов, сохраняя позы и все портреты звёзд."""
    import io
    from PIL import Image, ImageFilter

    if "extra" not in roles:
        return reference
    boxes = _boxes(reference)
    if len(boxes) != len(roles):
        return reference
    image = Image.open(io.BytesIO(reference)).convert("RGB")
    original = image.copy()
    for (x, y, w, h), role in zip(boxes, roles):
        if role == "extra":
            if replace_head and "star" not in roles:
                # На повторе убираем и контур причёски. Цвет берём из того же кадра.
                area = (max(0, x - w // 2), max(0, y - h // 2),
                        min(image.width, x + w * 3 // 2), min(image.height, y + h * 4 // 3))
                image.paste(original.crop(area).resize((1, 1)).getpixel((0, 0)), area)
                continue
            pad = min(w, h) // 3
            area = (max(0, x - pad), max(0, y - pad), min(image.width, x + w + pad), min(image.height, y + h + pad))
            image.paste(original.crop(area).filter(ImageFilter.GaussianBlur(min(w, h) / 3)), area)
    # Рамки могут пересекаться. Звезда всегда имеет приоритет.
    for (x, y, w, h), role in zip(boxes, roles):
        if role == "star":
            image.paste(original.crop((x, y, x + w, y + h)), (x, y))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


def scene_references(reference: bytes, roles: list[str], limit: int) -> list[bytes]:
    """Общий план задаёт композицию, отдельные портреты — внешность героев."""
    import io
    from PIL import Image
    from engine.publish.cover import to_jpeg

    layout = generation_reference(reference, roles)
    boxes = _boxes(reference)
    if len(boxes) != len(roles) or limit < 2:
        return [layout]
    if roles.count("star") >= limit - 1:
        # Большой коллаж: даём ряды целиком, не обрезая профили, которые не увидел детектор.
        rows = _rows(boxes)
        if not rows or limit < 4:
            return [layout]
        image = Image.open(io.BytesIO(layout)).convert("RGB")
        refs = [layout]
        for row in rows:
            top = min(boxes[i][1] - boxes[i][3] // 2 for i in row)
            bottom = max(boxes[i][1] + boxes[i][3] * 3 // 2 for i in row)
            out = io.BytesIO()
            image.crop((0, max(0, top), image.width, min(image.height, bottom))).save(out, "JPEG", quality=95)
            refs.append(out.getvalue())
        return refs
    image = Image.open(io.BytesIO(reference)).convert("RGB")
    refs = [to_jpeg(layout, 512)]
    for (x, y, w, h), role in zip(boxes, roles):
        if role != "star":
            continue
        rect = (max(0, x - w // 5), max(0, y - h // 3),
                min(image.width, x + w + w // 5), min(image.height, y + h + h // 8))
        out = io.BytesIO()
        image.crop(rect).save(out, "JPEG", quality=95)
        refs.append(out.getvalue())
    return refs


def _positions(reference: bytes, count: int) -> list[str]:
    """Детектор может пропустить профиль помощника. Нумеруем только найденные лица."""
    import io
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(reference)) as image:
            w, h = image.size
    except UnidentifiedImageError:
        return []
    boxes = _boxes(reference)
    if len(boxes) != count:
        return []
    return [f"x={100 * (x + fw / 2) / w:.0f}%, y={100 * (y + fh / 2) / h:.0f}%" for x, y, fw, fh in boxes]


def _centers(reference: bytes, count: int) -> str:
    return "; ".join(f"{i}: {xy}" for i, xy in enumerate(_positions(reference, count), 1))


def classify(llm, reference: bytes, count: int, hints: str, expected: int) -> list[str]:
    """Роли относятся к лицам оригинала. Позиции из people относятся к НОВОЙ картинке и здесь не годятся."""
    from engine.publish import cover

    user = f"В кадре крупных лиц: {count}. Подсказки только для сверки лиц: {hints[:1500]}"
    if centers := _centers(reference, count):
        user += f"\nТолько лица с этими центрами от левого верхнего угла: {centers}. Другие фигуры не нумеруй."
    if expected:
        user += "\nЕсть признаки обложки со знаменитостями. Проверь каждого отдельно."
    for _ in range(2):
        data = cover._ask_image(llm, "cover_face_roles", ROLES_RU, user, reference)
        roles = data.get("roles")
        if valid_roles(roles, count, expected):
            return roles
        user += ("\nРазбор неполный или противоречивый. Различай героев портретного коллажа и обслуживающих "
                 "сцену статистов. Сверь позиции по координатам. Если роль всё ещё неясна, оставь unknown.")
        log(f"Обложка: роли {str(roles)[:160]}, нужно {count} лиц, из них звёзд не меньше {expected}")
    raise cover.FaceRolesFailed("не удалось отличить знаменитостей от случайных людей — обложку не ставлю")


def role_block(roles: list[str], reference: bytes = b"", *, name: str = "") -> str:
    lines = ["Roles in image 1 by numbered face centers. In a grid read each row left to right, top row first. Keep these roles even when swapping positions:"]
    for i, role in enumerate(roles, 1):
        action = ("SAME public figure, new photograph, preserve gaze and signature features" if role == "star" else
                  "REPLACE this anonymous person with a different individual, new face, hairstyle, hair color and outfit, same role")
        lines.append(f"{i}. {action}.")
    if len(roles) > 1 and "star" in roles:
        lines.append("Check each inset and each partner separately. Never reuse the lead's face for another "
                     "person. Repeat an identity only where image 1 actually repeats it.")
    if reference and (centers := _centers(reference, len(roles))):
        lines.append(f"Face centers in image 1, measured from top left: {centers}.")
    if name:
        lines.append(f"Identity hint for the star portraits only: {name}. Trust the original faces over the name.")
    if "star" in roles and "extra" in roles:
        lines.append("Create a NEW photograph for the entire scene, including fresh portraits of each star. "
                     "Keep gaze, change expression, pose and lighting. Completely redraw the supporting cast. "
                     "Blurred faces are placeholders: replace them with sharp, "
                     "natural newly photographed people, no blur or masks. Keep each star in place. Replace anonymous helpers "
                     "outside the numbered faces. Preserve the original action and gaze.")
    return "\n".join(lines)


def cast_subject(title: str, prompt: str) -> bool:
    """Признаки подборки знаменитостей даже при ошибочном «известных людей нет» в том же ответе."""
    prompt = re.sub(r"\b(?:no|not|without) (?:any |a |real |recognizable |known )*(?:public figures?|celebrities|celebrity)\b",
                    "", prompt, flags=re.I)
    return bool(re.search(r"телезв[её]зд|зв[её]зд[а-я]*\s+[«\"“]?(?:ссср|тв|эстрады|шоу|кино|телевидения|аншлага)|"
                          r"знаменитост|телеведущ|зв[её]зд[а-я]*\s+первого канала|артист[а-я]*\s+(?:ссср|эстрады)|"
                          r"celebrity|celebrities|movie stars|public figures?|(?:tv|television) (?:presenters?|"
                          r"personalities|hosts?|entertainers?|stars?)|entertainment personalities",
                          title + "\n" + prompt, re.I))


def retry_hint(reason: str) -> str:
    """На единственный повтор передаём причины отсева всех вариантов, без свободного текста модели."""
    rules = {
        "количество лиц": "Restore every star portrait including small ones. Do not invent extra faces.",
        "случайного": "Use entirely different supporting actors, seen from behind.",
        "повтор лица": "Use a distinctly different person in the supporting role, never a second lead portrait.",
        "взгляда": "Match each shot separately: copy the precise pupil direction and head tilt for that shot.",
        "сходство": "Use the reference facial proportions and age even in small scene portraits.",
        "внешность": "Restore the exact identities from image 1 in every shot.",
        "надпись": ("Reserve clear space above the heads for the top labels. Keep the letters and banners "
                    "well outside the entire face and forehead. Reduce portraits slightly to make room."),
        "снимок": ("Take a different photograph of the flagged person. Change the mouth expression, "
                   "head tilt and facial lighting while keeping the gaze. Changing only clothes is insufficient."),
    }
    hints = [hint for key, hint in rules.items() if key in reason]
    slots = re.findall(r"портреты? №([0-9, ]+)", reason)
    if slots:
        hints.append("Pay particular attention to original face numbers " + ", ".join(slots) + ".")
    return " ".join(hints)


def portrait_prompt(shown: str, block: str, *, redo: bool = False, correction: str = "",
                    scene: bool = False) -> str:
    """Описание внешности из свободного ответа не используем: оно может требовать заменить всех людей."""
    from engine.publish.cover_prompts import BODY_EN, COLOR_EN, NO_FICTION_EN, PROFANITY_EN, SAFETY_EN

    if scene:
        block = ("LAYOUT GUIDE: preserve EACH appearance. If one star appears twice, keep them in BOTH photographs. "
                 "Use separate fresh shots with the original gaze and framing.\n" + block)
        return "\n\n".join(part for part in [
            "Create an entirely NEW photorealistic 16:9 YouTube collage from scratch. Image 1 is a LAYOUT GUIDE "
            "only. Re-stage the action a moment later, with visibly different poses, clothing, location details, "
            "light and facial expressions. Keep the visual style, emotion and placement of each element. "
            "Each following image except a labeled repair draft is an identity reference for one star appearance in numbered order, skipping extras. "
            "Photograph those people anew. Never paste, trace or upscale an input photograph. "
            "Match the precise eye direction of each shot, headwear, signature hairstyle, facial features and age.",
            correction, block, "Use only these exact headlines with the same typography and colors: " + shown,
            PROFANITY_EN, COLOR_EN, BODY_EN, NO_FICTION_EN, SAFETY_EN] if part)
    parts = [correction, block, PORTRAITS_EN,
             "Edit image 1 into a fresh 16:9 YouTube thumbnail. It is the authority for identity, original visual "
             "medium, framing, emotional hook, subject scale, placement, lighting and typography. Preserve all "
             "public figures even when no name is supplied. Use secondary photos only for the matching person. "
             "Keep the number and hierarchy of portraits. Change clothing colors, vary the background details "
             "within the same setting. Never copy and paste heads. Keep text clear of faces.",
             "Take another shot: vary natural expression and shoulder pose while keeping gaze." if redo else "",
             "Replace the lettering with ONLY the following lines, spelled exactly, matching the original "
             "font, scale, colors and position: " + shown, PROFANITY_EN, COLOR_EN, BODY_EN, NO_FICTION_EN, SAFETY_EN]
    return "\n\n".join(part for part in parts if part)


def cast_hint(story: str) -> str:
    """Из сценария в разбор попадают только возможные имена, без сюжета и надписей."""
    names = re.findall(r"(?=\b([A-ZА-ЯЁ][a-zа-яё-]{2,} [A-ZА-ЯЁ][a-zа-яё-]{2,})\b)", story)
    return ", ".join(name for name, _ in Counter(names).most_common(24))


def matches(original: list, current: list) -> bool:
    """Одно лицо варианта нельзя засчитать за двух героев. Порядок в кадре не важен."""
    if len(original) != len(current) or not original:
        return False
    pairs = [[i for i, v in enumerate(current) if float(r @ v) >= faces.HERO_MATCH] for r in original]
    owners: dict[int, int] = {}

    def assign(k: int, seen: set[int]) -> bool:
        for i in pairs[k]:
            if i in seen:
                continue
            seen.add(i)
            if i not in owners or assign(owners[i], seen):
                owners[i] = k
                return True
        return False

    return all(assign(k, set()) for k in range(len(original)))


LIKENESS_GAP = 0.12  # насколько вариант может быть менее похож на героя, чем самый похожий


def _variant_faces(path: Path, count: int, required: int) -> list:
    """После уменьшения коллажа детектор иногда теряет профиль. Перепроверяем без снижения порога сходства."""
    if count < 4:
        return faces.face_embeddings(path)
    found = faces.face_embeddings(path, profiles=True)
    if len(found) < required:
        detailed = faces.face_embeddings(path, profiles=True, max_side=1920)
        if len(detailed) > len(found):
            return detailed
    return found


def most_alike(original: list, roles: list[str], variants: list[Path], photos: Sequence[Path] = ()) -> list[Path]:
    """Варианты, где звёзды похожи на себя не хуже лучшего (по числу, а не «на глаз»: нейросеть одну и ту же пару
    оценивает по-разному). Сходство героя — с образцом или его настоящим фото; у варианта — по худшему из героев."""
    stars = [v for v, role in zip(original, roles) if role == "star"]
    if len(variants) < 2 or not stars:
        return variants
    real: list[list] = [[r] for r in stars]
    for path in photos:
        for face in faces.face_embeddings(path)[:1]:
            real[max(range(len(stars)), key=lambda i: float(stars[i] @ face))].append(face)
    scores = []
    for path in variants:
        found = _variant_faces(path, len(original), len(stars))
        scores.append(min(max((float(f @ r) for f in found for r in known), default=0.0) for known in real))
    keep = [v for v, score in zip(variants, scores) if score >= max(scores) - LIKENESS_GAP]
    if len(keep) < len(variants):
        log("Обложка: сходство героев — " + ", ".join(f"{v.name}: {s:.2f}" for v, s in zip(variants, scores))
            + f" — менее похожие в выбор не идут ({len(variants) - len(keep)})")
    return keep


def _photo_similarity(reference: bytes, variant: Path, count: int, visible: int) -> list[float] | None:
    """Сравниваем детали снимков независимо от места, масштаба и яркости лица."""
    import cv2
    import numpy as np

    def crops(data: bytes, *, profiles: bool, detailed: bool = False) -> list:
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            return []
        out = []
        boxes = faces.face_boxes(data, profiles=True, max_side=1920) if detailed else _boxes(data, profiles=profiles)
        for x, y, w, h in boxes:
            face = image[max(y, 0):y + h, max(x, 0):x + w]
            if not face.size:
                return []
            out.append(cv2.resize(face, (128, 128)))
        return out

    if not variant.is_file() or not reference:
        return None
    before, after = crops(reference, profiles=True), crops(variant.read_bytes(), profiles=count >= 4)
    if count >= 4 and len(after) < visible:
        after = crops(variant.read_bytes(), profiles=True, detailed=True)
    if len(before) != count or len(after) != visible or not before:
        return None
    # Центральная часть без одежды и фона. Рамки детектора могут немного смещаться.
    def score(a, b) -> float:
        return max(float(cv2.matchTemplate(a, cv2.resize(b[20:108, 20:108], (size, size)),
                                           cv2.TM_CCOEFF_NORMED).max()) for size in range(72, 107, 2))

    return [max(score(a, b) for b in after) for a in before]


ANSWER_TRIES = 3


def _complete(rows, count: int) -> bool:
    """Ответ есть по каждому герою и по каждому вопросу?"""
    return (isinstance(rows, list) and len(rows) == count and all(
        isinstance(row, dict) and all(isinstance(row.get(k), bool) for k in ("same_look", "same_gaze", "new_shot"))
        for row in rows))


def _story_copy(reference: bytes, variant: Path) -> bool:
    """Сравниваем превью целиком в одном масштабе. Сжатие и мелкий шум за переделку не считаем."""
    import io
    import numpy as np
    from PIL import Image

    def thumbnail(source):
        with Image.open(source) as image:
            return np.asarray(image.convert("RGB").resize((160, 90), Image.Resampling.BOX), dtype=np.int16)

    delta = np.abs(thumbnail(io.BytesIO(reference)) - thumbnail(variant))
    # Учитываем и локальные правки (надпись, одежда), и изменения по всей картинке.
    changed = (delta.max(axis=2) > 24).mean()
    return changed < 0.04 and delta.mean() < 7


def _small_detection(path: Path, count: int) -> bool:
    """На краю надписи над волосами детектор мог увидеть ещё одно маленькое лицо."""
    boxes = faces.face_boxes(path)
    if len(boxes) != count + 1:
        return False
    boxes.sort(key=lambda box: box[2] * box[3])
    x, y, w, h = boxes[0]
    if w * h * 9 >= boxes[1][2] * boxes[1][3]:
        return False
    # В другом масштабе ложная рамка может возникнуть в другом углу. Сверяем места.
    other = faces.face_boxes(path, max_side=960)

    def confirmed(box):
        x, y, w, h = box
        return any(x < a + c / 2 < x + w and y < b + d / 2 < y + h for a, b, c, d in other)

    return not confirmed(boxes[0]) and all(confirmed(box) for box in boxes[1:])


def problem(reference: bytes, original: list, variant: Path, llm, roles: list[str] | None = None, *,
            photos: Sequence[Path] = (), grid: bool = False) -> str:
    """Что не так с портретами варианта («» — всё верно). photos — настоящие фото героев, данные генератору."""
    from engine.publish import cover

    roles = roles if roles is not None else ["star"] * len(original)
    if len(roles) != len(original) or any(r not in ("star", "extra") for r in roles):
        return "не все лица разобраны"
    current = _variant_faces(variant, len(original), roles.count("star"))
    # У помощника может быть виден только затылок. Все появления звёзд обязательны.
    check_helpers = "extra" in roles and "star" in roles
    # На исходном коллаже детектор может пропустить профиль, видимый на новом. Нужна сверка всех кадров.
    panels = grid and "extra" not in roles and len(current) > len(original)
    # Только одиночная мелкая находка, не похожая ни на одну звезду. Все обязательные
    # портреты по-прежнему проверяем по векторам и по ответу редактора.
    small = (not grid and 0 < len(original) < 4 and roles.count("star") == len(original)
             and len(current) == len(original) + 1 and variant.is_file()
             and all(float(current[-1] @ v) < faces.HERO_MATCH for v in original)
             and _small_detection(variant, len(original)))
    # Репортажный снимок: вдали на приёме видны гости. Исключаем только мелкий фон
    # после проверки крупных портретов, затем редактор подтверждает состав сцены.
    crowd = False
    if not grid and roles == ["star", "star"] and len(current) > 3 and variant.is_file():
        boxes = faces.face_boxes(variant)
        if len(boxes) == len(current):
            areas = sorted((w * h for _, _, w, h in boxes), reverse=True)
            crowd = (max(areas[2:]) < 0.15 * min(areas[:2]) and matches(original, current[:2])
                     and all(float(v @ r) < faces.HERO_MATCH for v in current[2:] for r in original))
            if crowd:
                current = current[:2]
    if len(current) < roles.count("star") or (len(current) != len(original) and not (check_helpers or panels or small)):
        return "изменилось количество лиц"
    if "star" not in roles:
        return "обложка целиком повторяет образец" if _story_copy(reference, variant) else ""
    stars = [v for v, role in zip(original, roles) if role == "star"]
    extras = [v for v, role in zip(original, roles) if role == "extra"]
    if any(float(v @ r) >= faces.SAME_PERSON for v in current for r in extras):
        return "на обложке осталось лицо случайного человека с образца"
    found = [v for v in current if any(float(v @ r) >= faces.HERO_MATCH for r in stars)]
    # В паре профиль может не дотянуть до HERO_MATCH. Проверяем подмену статиста звездой
    # по двум совпадениям сразу — с исходным портретом и с его новой фотографией.
    if check_helpers and len(found) == len(stars):
        pairs = [(r, f) for r in stars for f in found if float(f @ r) >= faces.HERO_MATCH]
        for v in current:
            if any(v is f for f in found):
                continue
            if any(min(float(v @ r), float(v @ f)) >= faces.SAME_PERSON for r, f in pairs):
                return "состав героев изменился — повтор лица звезды вместо другого человека"
    if not matches(stars, found):
        missing = [str(i) for i, (face, role) in enumerate(zip(original, roles), 1)
                   if role == "star" and not any(float(face @ v) >= faces.HERO_MATCH for v in current)]
        detail = " — портреты №" + ", ".join(missing) if missing else ""
        return "состав или внешность героев не совпадает с образцом" + detail
    # Сходство SFace само по себе не отличает другой ракурс от копии того же снимка.
    closest = max(float(v @ r) for v in found for r in stars)
    if closest >= 0.99999:  # практически один и тот же вектор, остальные пары проверяем визуально
        copies = [str(i) for i, (face, role) in enumerate(zip(original, roles), 1)
                  if role == "star" and any(float(face @ v) >= 0.99999 for v in found)]
        return "тот же снимок героя — портреты №" + ", ".join(copies)
    sheet, layout = cover.contact_sheet(reference, [variant], photos)
    if photos:
        layout += PHOTOS_RU
    if extras:
        slots = ", ".join(str(i) for i, role in enumerate(roles, 1) if role == "star")
        layout += (f". По номерам центров на ОБРАЗЦЕ оцени только звёзд под номерами {slots}. "
                   f"В portraits не включай статистов.")
    if closest >= SAME_PHOTO:
        layout += ". Сходство лиц ожидаемо. Проверь, отличаются ли детали самих снимков."
    layout += f". Всего ответов в portraits: {len(stars)}, по одному на каждое появление звезды на образце"
    if extras or len(stars) > 1:
        if centers := _centers(reference, len(original)):
            layout += f". Центры лиц образца от левого верхнего угла: {centers}."
        layout += (" Если герой показан дважды, отдельно сравни крупный план с крупным планом, "
                   "а сцену со сценой. Взгляд в них может различаться. Повтор героя не ошибка только там, где это тот же человек на образце. Если другой партнёр "
                   "получил лицо главного героя, ставь same_look=false.")
    if check_helpers:
        layout += (" Добавь в корень JSON поле helpers_ok: true, если все портреты звёзд и действие "
                   "сохранены, а помощники и статисты заменены. Сравнивай именно лица, сходное положение "
                   "или одежда не доказывают совпадение. Статисты могут отвернуться, число людей массовки "
                   "на заднем плане может отличаться. Подмена звезды, копия лица статиста, искусственно "
                   "размытое лицо или сомнение — false.")
    system = CHECK_RU
    if small or crowd:
        system = system.replace('{"portraits":', '{"same_cast": true/false, "portraits":')
    if small:
        layout += (" Проверь число лиц отдельно. Детектор отметил маленькую область как возможное лишнее лицо. "
                   "same_cast=true только если нет нового лица, подмены или повтора героя. "
                   "Не считай за лицо волосы, буквы и фон. При сомнении false.")
    if crowd:
        layout += (" same_cast=true, если совпадает состав главных героев. Мелких гостей вдали на фоне не учитывай. "
                   "Оба главных героя должны совпадать. Любой новый участник сцены или дубль звезды — false.")
    if panels:
        system = system.replace('{"portraits":', '{"panels": [{"before": 2, "after": 2, "same_cast": true}], "portraits":')
        layout += (" В portraits оцени только пронумерованные лица. В panels отдельно проверь КАЖДЫЙ кадр по рядам, "
                   "включая профили и мелкие лица без номера. Укажи число людей на исходном и новом снимках "
                   "(before, after) и same_cast — все те же артисты узнаваемы, нет пропусков, подмен, копий снимков "
                   "и новых людей. При сомнении false.")
    if check_helpers:
        system = system.replace('{"portraits":', '{"helpers_ok": true/false, "portraits":')
    for attempt in range(ANSWER_TRIES):  # неполный ответ — это сбой ответа, а не брак обложки: переспрашиваем
        verdict = cover._ask_image(llm, "cover_portraits", system, layout, sheet)
        rows = verdict.get("portraits")
        if (small or crowd) and verdict.get("same_cast") is not True:
            return "изменилось количество лиц или не подтверждён состав героев"
        if panels:
            frames = verdict.get("panels")
            if not isinstance(frames, list) or not frames or not all(
                    isinstance(f, dict) and type(f.get("before")) is int and type(f.get("after")) is int
                    and isinstance(f.get("same_cast"), bool) for f in frames):
                continue
            if (any(f["before"] != f["after"] or not f["same_cast"] or f["before"] < 0 for f in frames)
                    or sum(f["after"] for f in frames) < len(current)):
                return "изменилось количество лиц или состав героев в кадрах коллажа"
        if _complete(rows, len(stars)) and (not check_helpers or isinstance(verdict.get("helpers_ok"), bool)):
            break
        got = len(rows) if isinstance(rows, list) else 0
        if attempt + 1 < ANSWER_TRIES:
            log(f"Обложка: {variant.name} — неполный ответ о портретах ({got} из {len(stars)}) — переспрашиваю")
    else:
        if check_helpers:
            return "не удалось подтвердить количество лиц в сцене"
        return "не все портреты проверены"
    if check_helpers and not verdict["helpers_ok"]:
        return "не подтверждены замена случайного человека и количество лиц в сцене"
    slots = [i for i, role in enumerate(roles, 1) if role == "star"]
    for slot, row in zip(slots, rows):
        if not row["same_look"] or not row["same_gaze"]:
            log(f"Обложка: {variant.name} — {str(row.get('why') or '')[:220]}")
        if row.get("same_look") is not True:
            return f"не подтверждено сходство с образцом — портрет №{slot}"
        if row.get("same_gaze") is not True:
            return f"изменилось направление взгляда героя — портрет №{slot}"
    disputed = any(not row["new_shot"] for row in rows)
    if disputed or closest >= SAME_PHOTO:
        scores = _photo_similarity(reference, variant, len(original), len(current))
        if scores is None:
            return "тот же снимок героя" if disputed else ""
        # Спорное совпадение проверяем у того портрета, о котором говорил редактор.
        star_scores = [score for score, role in zip(scores, roles) if role == "star"]
        for slot, row, score in zip(slots, rows, star_scores):
            if score >= 0.985 or (not row["new_shot"] and score >= 0.93):
                return f"тот же снимок героя — портрет №{slot}"
    return ""
