"""`yua` 명령.

  yua chat   [--model M] [--once "질문"]          대화 (transformers)
  yua eval   [--model M] --data eval_math.jsonl   수학 시험 점수 (정답 숫자 코드 채점)
  yua export mixtral SRC OUT                      옛 YUA(HF) → Mixtral 형식
  yua export gguf MIXTRAL OUT.gguf --llama-cpp DIR [--quant Q4_K_M]
                                                  llama.cpp / Ollama 용

M = Mixtral 형식 YUA 폴더 또는 Hugging Face 저장소 이름.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_MODEL = "jungwon-ai/YUA-MoE-9.45B-step27500-mixtral"
TOOLS = Path(__file__).resolve().parent.parent / "tools"


def load(model: str, lora: str = ""):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    # use_fast=False: 빠른 토크나이저는 YUA 의 정규화(nmt_nfkc)를 못 따라 해서 학습 때와 토큰이 달라짐
    tok = AutoTokenizer.from_pretrained(model, use_fast=False)
    tok.padding_side = "left"
    kw = {"torch_dtype": "auto"}
    if torch.cuda.is_available():
        kw["device_map"] = "auto"
    m = AutoModelForCausalLM.from_pretrained(model, **kw)
    if lora:
        from peft import PeftModel
        m = PeftModel.from_pretrained(m, lora)
    return tok, m.eval()


def _gen(tok, m, batch_msgs, max_new, temp):
    import torch
    texts = [tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False) for msgs in batch_msgs]
    enc = tok(texts, return_tensors="pt", padding=True, add_special_tokens=False).to(m.device)
    kw = dict(max_new_tokens=max_new, pad_token_id=tok.pad_token_id, eos_token_id=[tok.eos_token_id, 2])
    if temp > 0:
        kw.update(do_sample=True, temperature=temp, top_p=0.9, repetition_penalty=1.1)
    else:
        kw.update(do_sample=False, repetition_penalty=1.0)
    with torch.no_grad():
        out = m.generate(**enc, **kw)
    return [tok.decode(o[enc["input_ids"].shape[1]:], skip_special_tokens=True).strip() for o in out]


def cmd_chat(a):
    tok, m = load(a.model, a.lora)
    hist = [{"role": "system", "content": a.system}] if a.system else []
    while True:
        q = a.once if a.once is not None else input("나> ").strip()
        if not q or q in ("/exit", "/quit"):
            return
        hist.append({"role": "user", "content": q})
        t = time.time()
        ans = _gen(tok, m, [hist], a.max_new, a.temp)[0]
        hist.append({"role": "assistant", "content": ans})
        print(f"YUA> {ans}   ({time.time() - t:.1f}s)", flush=True)
        if a.once is not None:
            return


def cmd_eval(a):
    from . import mathgrade as M
    rows = [json.loads(x) for x in open(a.data, encoding="utf-8")][:a.n]
    tok, m = load(a.model, a.lora)
    outs = []
    for i in range(0, len(rows), a.bs):
        outs += _gen(tok, m, [[{"role": "user", "content": r["question"]}] for r in rows[i:i + a.bs]], a.max_new, 0.0)
        print(f"  {len(outs)}/{len(rows)}", file=sys.stderr, flush=True)
    ok = [M.grade(o, M.parse_number(r["gold"])) for o, r in zip(outs, rows)]
    by = {}
    for r, k in zip(rows, ok):
        by.setdefault(r.get("lang", "?"), []).append(k)
    res = {"acc": round(100 * sum(ok) / max(1, len(ok)), 1), "n": len(ok),
           **{f"acc_{k}": round(100 * sum(v) / len(v), 1) for k, v in by.items()}}
    print(json.dumps(res, ensure_ascii=False))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as w:
            for r, o, k in zip(rows, outs, ok):
                w.write(json.dumps({"q": r["question"], "gold": r["gold"], "out": o, "ok": k}, ensure_ascii=False) + "\n")


def cmd_export(a):
    py = sys.executable
    if a.kind == "mixtral":
        sys.exit(subprocess.call([py, str(TOOLS / "export_mixtral.py"), a.src, a.out]))
    out = Path(a.out)
    tmp = out.with_suffix(".f16.gguf")
    rc = subprocess.call([py, str(TOOLS / "hf_to_gguf_yua.py"), a.llama_cpp, a.src, "--pad-ffn", "256",
                          "--outtype", "f16", "--outfile", str(tmp)])
    if rc:
        sys.exit(rc)
    if a.quant.lower() == "f16":
        tmp.rename(out)
        return
    q = Path(a.llama_cpp) / "build" / "bin" / "llama-quantize"
    rc = subprocess.call([str(q), str(tmp), str(out), a.quant])
    if rc == 0:
        tmp.unlink()
    sys.exit(rc)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="yua", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("chat", "eval"):
        p = sub.add_parser(name)
        p.add_argument("--model", default=DEFAULT_MODEL)
        p.add_argument("--lora", default="", help="LoRA 어댑터 폴더 (Kaggle 학습 결과)")
        p.add_argument("--max-new", type=int, default=384)
    c = sub.choices["chat"]
    c.add_argument("--once", default=None, help="한 번만 묻고 끝")
    c.add_argument("--system", default="")
    c.add_argument("--temp", type=float, default=0.7)
    e = sub.choices["eval"]
    e.add_argument("--data", required=True)
    e.add_argument("--n", type=int, default=250)
    e.add_argument("--bs", type=int, default=8)
    e.add_argument("--out", default="")
    x = sub.add_parser("export")
    x.add_argument("kind", choices=["mixtral", "gguf"])
    x.add_argument("src")
    x.add_argument("out")
    x.add_argument("--llama-cpp", default="llama.cpp")
    x.add_argument("--quant", default="Q4_K_M")
    a = ap.parse_args(argv)
    {"chat": cmd_chat, "eval": cmd_eval, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    main()
