"""Проверка портретов на обложке: каждому лицу образца соответствует своё лицо на новом снимке."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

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
3. new_shot — другой снимок: отличаются мимика, поза, детали съёмки. Менять направление взгляда для этого не нужно.
Перестановка разрешена. Положение на обложке, одежда и фон сами по себе не доказывают смену снимка.
Точно та же голова, просто перенесённая на новое место, — false. Надписи не оценивай.
Только JSON: {"portraits": [{"where": "где теперь", "why": "черты, куда смотрит на каждом снимке, отличие фото",
"same_look": true/false, "same_gaze": true/false, "new_shot": true/false}]}."""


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
             "featured people even when no name is supplied. Use secondary photos only for the matching person. "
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


def problem(reference: bytes, original: list, variant: Path, llm) -> str:
    from engine.publish import cover

    current = faces.face_embeddings(variant)
    if not matches(original, current):
        return "состав или внешность героев не совпадает с образцом"
    # Сходство SFace само по себе не отличает другой ракурс от копии того же снимка.
    closest = max(float(v @ r) for v in current for r in original)
    if closest >= 0.95:  # почти идентичный портрет, даже если его перенесли в другой угол
        return "тот же снимок героя"
    sheet, layout = cover.contact_sheet(reference, [variant])
    if closest >= SAME_PHOTO:
        layout += ". Особенно внимательно проверь ракурсы: есть очень близкое совпадение лиц."
    verdict = cover._ask_image(llm, "cover_portraits", CHECK_RU, layout, sheet)
    rows = verdict.get("portraits")
    if not isinstance(rows, list) or len(rows) != len(original):
        return "не все портреты проверены"
    for row in rows:
        if not isinstance(row, dict) or row.get("same_look") is not True:
            return "не подтверждено сходство с образцом"
        if row.get("same_gaze") is not True:
            return "изменилось направление взгляда героя"
        if row.get("new_shot") is not True:
            return "тот же снимок героя"
    return ""
