"""sft_data → Kaggle 데이터셋

  python train/prep_data.py SFT_DATA_DIR OUT_DIR
 (train_sft.jsonl / star_pool.jsonl / eval_math.jsonl).

- eval_math : en 150 + ko 100, 숫자 정답 하나인 수학 — 학습에 절대 안 씀
- star_pool : 숫자 정답 수학 en·ko 의 절반 — 풀이는 버리고 '문제 + 정답 숫자'만 (자가개선용)
- train_sft : 나머지 전부 (대화·코드·번역·안전 + 남은 수학 풀이)
"""
import json, random, re, sys
from collections import Counter
from pathlib import Path

import argparse
import shutil

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from yua import mathgrade as M  # noqa: E402

_ap = argparse.ArgumentParser()
_ap.add_argument("src", help="sft_data 폴더 (chat_en.jsonl, math_ko.jsonl ...)")
_ap.add_argument("out", help="Kaggle 데이터셋으로 올릴 폴더")
_a = _ap.parse_args()
SRC, OUT = Path(_a.src), Path(_a.out)
OUT.mkdir(parents=True, exist_ok=True)
shutil.copy(ROOT / "yua" / "mathgrade.py", OUT / "yuamath.py")   # 노트북이 같은 채점 함수를 쓰게
rnd = random.Random(20261214)


def clean(rec):
    msgs = rec.get("messages") if isinstance(rec, dict) else None
    if not msgs:
        return None
    out = []
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant") or not isinstance(m.get("content"), str):
            return None
        if not m["content"].strip():
            return None
        out.append({"role": m["role"], "content": m["content"].strip()})
    if out[-1]["role"] != "assistant" or not any(m["role"] == "user" for m in out):
        return None
    return out


def norm(q):
    return re.sub(r"\W+", "", q).lower()


sft, star, ev = [], [], []
seen_num = set()
dropped = Counter()
numeric = {"en": [], "ko": []}
for f in sorted(SRC.glob("*.jsonl")):
    kind, lang = f.stem.split("_")
    for line in open(f, encoding="utf-8"):
        try:
            msgs = clean(json.loads(line))
        except json.JSONDecodeError:
            msgs = None
        if msgs is None:
            dropped[f.name] += 1
            continue
        row = {"kind": kind, "lang": lang, "messages": msgs}
        if kind == "math" and lang in numeric:
            g = M.parse_number(M.answer_text(msgs[-1]["content"]))
            if g is not None and len(msgs) == 2:
                k = norm(msgs[0]["content"])
                if k in seen_num:
                    dropped["dup_math"] += 1
                    continue
                seen_num.add(k)
                row["gold"] = str(g)
                numeric[lang].append(row)
                continue
        sft.append(row)

for lang, n_eval in (("en", 150), ("ko", 100)):
    rows = numeric[lang]
    rnd.shuffle(rows)
    ev += rows[:n_eval]
    rest = rows[n_eval:]
    half = len(rest) // 2
    for r in rest[:half]:
        star.append({"lang": lang, "question": r["messages"][0]["content"], "gold": r["gold"]})
    sft += rest[half:]

evn = {norm(r["messages"][0]["content"]) for r in ev}
def user_qs(r):
    return [norm(m["content"]) for m in r["messages"] if m["role"] == "user"]
before = len(sft)
sft = [r for r in sft if not any(q in evn for q in user_qs(r))]
star = [r for r in star if norm(r["question"]) not in evn]
print("시험문제와 겹쳐 뺀 학습줄", before - len(sft))
ev = [{"lang": r["lang"], "question": r["messages"][0]["content"], "gold": r["gold"]} for r in ev]
rnd.shuffle(sft)
for name, rows in (("train_sft", sft), ("star_pool", star), ("eval_math", ev)):
    with open(OUT / f"{name}.jsonl", "w", encoding="utf-8") as w:
        for r in rows:
            w.write(json.dumps(r, ensure_ascii=False) + "\n")
print("버림", dict(dropped))
print("sft", len(sft), Counter(r["kind"] for r in sft))
print("star", len(star), Counter(r["lang"] for r in star))
print("eval", len(ev), Counter(r["lang"] for r in ev))
# 중복 검사: 시험 문제가 학습에 섞이면 안 됨
evq = {norm(r["question"]) for r in ev}
leak = sum(1 for r in sft if any(q in evq for q in user_qs(r)))
leak += sum(1 for r in star if norm(r["question"]) in evq)
print("시험문제 누출", leak)
