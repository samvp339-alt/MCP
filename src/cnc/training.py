"""新人の教育: アラームの新人向け説明と、アラームのクイズ。

- explain_alarm: 参照データ（alarm_guide.csv / alarm_types.csv）から、種別の説明・内容・原因・
                 確認手順・安全上の注意・連絡する条件をまとめる（CNC にはアクセスしない）
- make_quiz    : alarm_guide.csv から選択式の問題を作る。この機械で最近よく出たアラームを優先する

説明やクイズの中身は CSV に書かれたものだけを使い、書かれていないことは足さない。
"""

from __future__ import annotations

import random
import re

from src.cnc.models import NOTE_NO_GUIDE, AlarmExplanation, AlarmGuide, ExplainResult, QuizQuestion
from src.cnc.reference import get_reference

NOTE_EXAMPLE = "解説に【記入例】が含まれています。内容が正しいか確認してから教材に使ってください。"
DEFAULT_ESCALATE = "判断に迷ったら、作業を止めて先輩や保全担当に連絡してください。"

_CODE_RE = re.compile(r"^([A-Z]+)0*(\d+)$")


def normalize_code(code: str) -> tuple[str, str]:
    """"ps 10" → ("PS0010", "PS")。形式が違えばそのまま大文字にして種別は空。"""
    text = code.strip().upper().replace(" ", "")
    m = _CODE_RE.match(text)
    if not m:
        return text, ""
    return f"{m.group(1)}{int(m.group(2)):04d}", m.group(1)


def _is_example(guide: AlarmGuide) -> bool:
    fields = [guide.title, guide.cause, guide.action, guide.caution, guide.escalate, *guide.steps]
    return any("記入例" in f for f in fields)


# ---------------------------------------------------------------------------
# 新人向けの説明
# ---------------------------------------------------------------------------


def explain_alarm(code: str) -> ExplainResult:
    code, alarm_type = normalize_code(code)
    reference = get_reference()
    guide = reference.alarm_guide(code)
    type_info = reference.alarm_type(alarm_type) if alarm_type else None
    notes: list[str] = []

    lines = [f"# {code} のアラーム（新人向けの説明）", ""]
    lines.append("## どんな種類のアラーム？")
    if type_info:
        lines.append(f"{type_info.type}: {type_info.name}。{type_info.description}".rstrip("。") + "。")
    elif alarm_type:
        lines.append(f"{alarm_type} 系のアラームです（種別の説明は未登録です）。")
    else:
        lines.append("アラームコードの形式がわかりません（例: PS0010）。")
    lines.append("")

    if guide is None:
        lines += [
            "## 内容",
            "このアラームの解説はまだ登録されていません。自分で判断せず、先輩や保全担当に連絡してください。",
            "",
        ]
        notes.append(NOTE_NO_GUIDE)
    else:
        lines += ["## 内容", guide.title, ""]
        if guide.cause:
            lines += ["## 主な原因", guide.cause, ""]
        if guide.steps:
            lines += ["## 現場での確認手順"] + [f"{i}. {s}" for i, s in enumerate(guide.steps, start=1)] + [""]
        if guide.action:
            lines += ["## 対処", guide.action, ""]
        if guide.caution:
            lines += ["## 安全上の注意", guide.caution, ""]
        else:
            notes.append("安全上の注意（caution 列）が未登録です。")
        lines += ["## 自分で対応せず連絡するとき", guide.escalate or DEFAULT_ESCALATE, ""]
        if not guide.escalate:
            notes.append("連絡する条件（escalate 列）が未登録のため、一般的な案内を入れています。")
        if _is_example(guide):
            notes.append(NOTE_EXAMPLE)

    return ExplainResult(
        code=code,
        found=guide is not None,
        explanation=AlarmExplanation(code=code, type=alarm_type, type_info=type_info, guide=guide),
        text="\n".join(lines).rstrip(),
        notes=notes,
    )


# ---------------------------------------------------------------------------
# クイズ
# ---------------------------------------------------------------------------

QUESTION_KINDS = [
    ("cause", "の主な原因はどれ？"),
    ("action", "が出たときの対処はどれ？"),
]


def make_quiz(
    guides: dict[str, AlarmGuide], frequent: list[str], count: int, seed: int | None = None
) -> tuple[list[QuizQuestion], list[str]]:
    """選択式の問題を作る。(問題, notes) を返す。

    frequent に入っているコードを先に、残りはランダムに出題する。
    原因と対処を交互に問い、ほかのアラームの原因・対処を誤りの選択肢にする（最大 4 択）。
    """
    rng = random.Random(seed)
    rest = [c for c in guides if c not in frequent]
    rng.shuffle(rest)
    order = [c for c in frequent if c in guides] + rest

    questions: list[QuizQuestion] = []
    for code in order:
        if len(questions) >= count:
            break
        guide = guides[code]
        kinds = QUESTION_KINDS if len(questions) % 2 == 0 else QUESTION_KINDS[::-1]
        for field, suffix in kinds:
            correct = getattr(guide, field)
            pool = sorted({getattr(g, field) for c, g in guides.items() if c != code} - {correct, ""})
            if not correct or not pool:
                continue
            choices = rng.sample(pool, min(3, len(pool))) + [correct]
            rng.shuffle(choices)
            questions.append(
                QuizQuestion(
                    number=len(questions) + 1,
                    code=code,
                    question=f"{code}（{guide.title}）{suffix}",
                    choices=choices,
                    answer=choices.index(correct) + 1,
                    explanation=f"{code}: 原因は「{guide.cause}」。対処は「{guide.action}」。",
                )
            )
            break

    notes: list[str] = []
    if len(questions) < count:
        notes.append(
            f"問題は {len(questions)} 問しか作れませんでした（alarm_guide.csv に原因・対処が登録された"
            "アラームが 2 件以上必要です。登録を増やすと問題も増えます）。"
        )
    if any(_is_example(guides[q.code]) for q in questions):
        notes.append(NOTE_EXAMPLE)
    return questions, notes
