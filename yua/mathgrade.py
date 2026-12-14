"""YUA 수학 채점 — 정답 줄('Final answer:' / '최종 답:')에서 숫자 하나를 뽑아 비교.

데이터 정리(prep)와 Kaggle 노트북이 같은 함수를 써야 채점 기준이 안 갈림.
"""
import re
from fractions import Fraction

MARKERS = ("Final answer:", "최종 답:", "最終的な答え:", "最终答案:", "Final Answer:")
_FRAC = re.compile(r"\\[dt]?frac\{\s*(-?[\d.]+)\s*\}\{\s*(-?[\d.]+)\s*\}")
_NUM = re.compile(r"-?\d+(?:\.\d+)?(?:\s*/\s*-?\d+(?:\.\d+)?)?")


def answer_text(text: str):
    """마지막 정답 표시 뒤 글자 (없으면 None)."""
    best = None
    for m in MARKERS:
        i = text.rfind(m)
        if i >= 0 and (best is None or i > best[0]):
            best = (i, m)
    if best is None:
        return None
    return text[best[0] + len(best[1]):].strip().splitlines()[0] if text[best[0] + len(best[1]):].strip() else ""


def parse_number(ans: str):
    """정답 글자 → 숫자 하나 (Fraction). 숫자가 0개거나 2개 이상이면 None."""
    if ans is None:
        return None
    s = ans.replace(",", "").replace("$", "").replace("\\%", "%").replace("−", "-")
    s = _FRAC.sub(lambda m: f"{m.group(1)}/{m.group(2)}", s)
    s = re.sub(r"\\left|\\right|\\,|\\!|\\boxed\{|\\text\{[^}]*\}", " ", s)
    nums = _NUM.findall(s)
    if len(nums) != 1:
        return None
    t = nums[0].replace(" ", "")
    try:
        if "/" in t:
            a, b = t.split("/")
            return Fraction(a) / Fraction(b)
        return Fraction(t)
    except (ValueError, ZeroDivisionError):
        return None


def same(a, b) -> bool:
    if a is None or b is None:
        return False
    if a == b:
        return True
    return abs(float(a) - float(b)) <= 1e-4 * max(1.0, abs(float(b)))


def grade(output: str, gold) -> bool:
    return same(parse_number(answer_text(output)), gold)
