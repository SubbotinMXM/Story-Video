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
    "Even without a name, preserve each featured public figure exactly once, instantly recognizable at phone size. "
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
Иди по крупным портретам образца слева направо. Для каждого отдельно укажи:
1. same_look — мгновенно узнаваем тот же человек, возраст, черты, форма и объём причёски, цвет волос, усы,
борода, очки. Чужое лицо, двойник, потеря характерной детали, сомнение в сходстве — false.
2. same_gaze — сохранены направление взгляда и подача. Смотрел в камеру анфас — и здесь анфас со взглядом
в объектив. Если на образце взгляд в сторону, сохраняй его. Сравнивай каждого героя с ним самим после перестановки.
3. new_shot — сравни сами портреты после мысленного совмещения лиц. Та же звезда, та же причёска,
анфас, похожая улыбка и взгляд в камеру ожидаемы. Не требуй смены ракурса или эмоции. Достаточно
заметной разницы в выражении глаз, линии улыбки, наклоне головы или светотени на лице.
Если видна та же вырезанная голова со всеми деталями, ставь false: перестановка, перекраска,
новый костюм, надпись или фон сами по себе не меняют снимок. Укажи конкретную деталь в why.
Только JSON: {"portraits": [{"where": "где теперь", "why": "черты, куда смотрит на каждом снимке, отличие фото",
"same_look": true/false, "same_gaze": true/false, "new_shot": true/false}]}."""

# Генератор получает и образец, и другое настоящее фото героя — судить только по образцу нельзя (26.12.2026: у
# Мордюковой на образце стрижка, на найденном фото косы, и все варианты с косами браковались как «не та актриса»).
PHOTOS_RU = """. На листе есть НАСТОЯЩИЕ ФОТО тех же героев, программа сама дала их художнику. Внешность звезды
бывает разной, поэтому для same_look причёска, усы, борода, очки, украшения и возраст верны, если они как на ОБРАЗЦЕ ИЛИ как
на НАСТОЯЩЕМ ФОТО этого же человека. Черты лица сверяй с обоими снимками. Чужое лицо, двойник или деталь внешности, которой
нет ни на одном из них, — по-прежнему false. Взгляд и new_shot сравнивай только с ОБРАЗЦОМ. Сами НАСТОЯЩИЕ ФОТО в ответ не
включай"""


ROLES_RU = """Ты проверяешь только роль каждого лица на исходной обложке. Иди слева направо по центру лица.
star — реальный известный человек. В подборке звёзд не нужно знать точное имя, чтобы отметить звезду.
extra — случайный человек, статист, модель или вымышленный персонаж. Рядом со звездой могут быть обычные люди.
Не приписывай имена по одному лишь упоминанию в тексте или заголовке. При сомнении — unknown.
Только JSON: {"roles": ["star", "extra"]}. Одна роль на каждый указанный портрет, без пропусков."""


def valid_roles(roles, count: int, expected: int) -> bool:
    return (isinstance(roles, list) and len(roles) == count and all(r in ("star", "extra") for r in roles)
            and roles.count("star") >= expected)


def classify(llm, reference: bytes, count: int, hints: str, expected: int) -> list[str]:
    """Роли относятся к лицам оригинала. Позиции из people относятся к НОВОЙ картинке и здесь не годятся."""
    from engine.publish import cover

    user = f"В кадре крупных лиц: {count}. Подсказки только для сверки лиц: {hints[:1500]}"
    if expected:
        user += "\nЕсть признаки обложки со знаменитостями. Проверь каждого отдельно."
    for _ in range(2):
        data = cover._ask_image(llm, "cover_face_roles", ROLES_RU, user, reference)
        roles = data.get("roles")
        if valid_roles(roles, count, expected):
            return roles
        user += "\nРазбор неполный или противоречивый. Ещё раз сверь все лица с оригиналом, не угадывай."
    raise cover.CoverError("не удалось отличить знаменитостей от случайных людей — обложку не ставлю")


def role_block(roles: list[str]) -> str:
    lines = ["Roles in image 1, left to right by face center. Keep these roles even when swapping positions:"]
    for i, role in enumerate(roles, 1):
        action = ("SAME public figure, new photograph, preserve gaze and signature features" if role == "star" else
                  "REPLACE this anonymous person with a different individual, new face and hairstyle, same role")
        lines.append(f"{i}. {action}.")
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


def portrait_prompt(shown: str, block: str, *, redo: bool = False) -> str:
    """Описание внешности из свободного ответа не используем: оно может требовать заменить всех людей."""
    from engine.publish.cover_prompts import BODY_EN, COLOR_EN, NO_FICTION_EN, PROFANITY_EN, SAFETY_EN

    parts = [PORTRAITS_EN,
             "Edit image 1 into a fresh 16:9 YouTube thumbnail. It is the authority for identity, original visual "
             "medium, framing, emotional hook, subject scale, placement, lighting and typography. Preserve all "
             "public figures even when no name is supplied. Use secondary photos only for the matching person. "
             "Keep the number and hierarchy of portraits. Change clothing colors, vary the background details "
             "within the same setting. Never copy and paste heads. Keep text clear of faces.",
             "Take another shot: vary natural expression and shoulder pose while keeping gaze." if redo else "",
             block, "Replace the lettering with ONLY the following lines, spelled exactly, matching the original "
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
        found = faces.face_embeddings(path)
        scores.append(min(max((float(f @ r) for f in found for r in known), default=0.0) for known in real))
    keep = [v for v, score in zip(variants, scores) if score >= max(scores) - LIKENESS_GAP]
    if len(keep) < len(variants):
        log("Обложка: сходство героев — " + ", ".join(f"{v.name}: {s:.2f}" for v, s in zip(variants, scores))
            + f" — менее похожие в выбор не идут ({len(variants) - len(keep)})")
    return keep


def _photo_similarity(reference: bytes, variant: Path, count: int) -> float | None:
    """Сравниваем детали снимков независимо от места, масштаба и яркости лица."""
    import cv2
    import numpy as np

    def crops(data: bytes) -> list:
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            return []
        out = []
        for x, y, w, h in faces.face_boxes(data):
            face = image[max(y, 0):y + h, max(x, 0):x + w]
            if not face.size:
                return []
            out.append(cv2.resize(face, (128, 128)))
        return out

    if not variant.is_file() or not reference:
        return None
    before, after = crops(reference), crops(variant.read_bytes())
    if len(before) != count or len(after) != count or not before:
        return None
    # Центральная часть без одежды и фона. Рамки детектора могут немного смещаться.
    return max(float(cv2.matchTemplate(a, cv2.resize(b[20:108, 20:108], (size, size)),
                                       cv2.TM_CCOEFF_NORMED).max())
               for a in before for b in after for size in range(72, 107, 2))


ANSWER_TRIES = 3


def _complete(rows, count: int) -> bool:
    """Ответ есть по каждому герою и по каждому вопросу?"""
    return (isinstance(rows, list) and len(rows) == count and all(
        isinstance(row, dict) and all(isinstance(row.get(k), bool) for k in ("same_look", "same_gaze", "new_shot"))
        for row in rows))


def problem(reference: bytes, original: list, variant: Path, llm, roles: list[str] | None = None, *,
            photos: Sequence[Path] = ()) -> str:
    """Что не так с портретами варианта («» — всё верно). photos — настоящие фото героев, данные генератору."""
    from engine.publish import cover

    roles = roles if roles is not None else ["star"] * len(original)
    if len(roles) != len(original) or any(r not in ("star", "extra") for r in roles):
        return "не все лица разобраны"
    current = faces.face_embeddings(variant)
    if len(current) != len(original):
        return "изменилось количество лиц"
    stars = [v for v, role in zip(original, roles) if role == "star"]
    extras = [v for v, role in zip(original, roles) if role == "extra"]
    if any(float(v @ r) >= faces.SAME_PERSON for v in current for r in extras):
        return "на обложке осталось лицо случайного человека с образца"
    if not stars:
        return ""
    found = [v for v in current if any(float(v @ r) >= faces.HERO_MATCH for r in stars)]
    if not matches(stars, found):
        return "состав или внешность героев не совпадает с образцом"
    # Сходство SFace само по себе не отличает другой ракурс от копии того же снимка.
    closest = max(float(v @ r) for v in found for r in stars)
    if closest >= 0.99999:  # практически один и тот же вектор, остальные пары проверяем визуально
        return "тот же снимок героя"
    sheet, layout = cover.contact_sheet(reference, [variant], photos)
    if photos:
        layout += PHOTOS_RU
    if extras:
        slots = ", ".join(str(i) for i, role in enumerate(roles, 1) if role == "star")
        layout += (f". Слева направо на ОБРАЗЦЕ оцени только звёзд под номерами {slots}. "
                   f"Случайные люди заменены намеренно, не включай их в ответ.")
    if closest >= SAME_PHOTO:
        layout += ". Сходство лиц ожидаемо. Проверь, отличаются ли детали самих снимков."
    layout += f". Всего ответов в portraits: {len(stars)}, по одному на каждого героя образца"
    rows = None
    for _ in range(ANSWER_TRIES):  # неполный ответ — это сбой ответа, а не брак обложки: переспрашиваем
        rows = cover._ask_image(llm, "cover_portraits", CHECK_RU, layout, sheet).get("portraits")
        if _complete(rows, len(stars)):
            break
        got = len(rows) if isinstance(rows, list) else 0
        log(f"Обложка: {variant.name} — нейросеть проверила не всех героев ({got} из {len(stars)}) — переспрашиваю")
    else:
        return "не все портреты проверены"
    for row in rows:
        if row.get("same_look") is not True:
            return "не подтверждено сходство с образцом"
        if row.get("same_gaze") is not True:
            return "изменилось направление взгляда героя"
    disputed = any(not row["new_shot"] for row in rows)
    if disputed or closest >= SAME_PHOTO:
        similarity = _photo_similarity(reference, variant, len(original))
        # Явная копия запрещена. В спорном диапазоне доверяем визуальной оценке.
        if similarity is not None and similarity >= 0.985:
            return "тот же снимок героя"
        if disputed and (similarity is None or similarity >= 0.93):
            return "тот же снимок героя"
    return ""
