"""YUA 자가개선(STaR) — vLLM 으로 빠르게 풀고, PyTorch 로 학습. Kaggle T4x2 용.

한 라운드:  [vLLM] 문제마다 K번 풀기 → [코드] 정답 숫자 채점 → 맞은 풀이만 → [PyTorch] LoRA 학습
           → [PyTorch] LoRA 를 모델에 합쳐 저장 → [vLLM] 시험 250문제 그리디 → 점수

GPU 는 한 번에 한 프로그램만 쓰므로 단계마다 따로 띄운다(subprocess). vLLM 은 Kaggle 기본 torch 를
건드리지 않게 별도 가상환경에 설치. vLLM 이 안 되면 같은 일을 HF generate 로 (느리지만 멈추지 않음).

토큰: vLLM 에는 글이 아니라 원본 sentencepiece 로 바꾼 토큰 번호를 직접 넣고(skip_tokenizer_init),
나온 번호도 우리가 글로 바꾼다 → 어느 엔진이든 학습 때와 같은 토큰.

  python yua_star.py loop  [옵션]                       전체 (Kaggle 노트북 진입점)
  python yua_star.py gen   --model D --inp I --out O ...   (내부용)
  python yua_star.py train --model D --adapter A ...       (내부용)
  python yua_star.py merge --model D --adapter A --out O   (내부용)
"""
import argparse
import glob
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
IM_S, IM_E, EOS, PAD = 4, 5, 2, 3
STOP = [IM_E, EOS, 0, 1, PAD, IM_S]   # 이 중 하나가 나오면 그 답은 끝


def fix_im_end(m):
    """<|im_end|> 출력 줄이 <unk>·<s>·<pad>·<|im_start|> 와 똑같다(사전학습 때 정답으로 한 번도 안 나옴).
    학습된 </s> 줄을 복사해 '끝' 이 되게 한다 — 학습·합치기 둘 다 (합친 모델에 그대로 저장됨)."""
    import torch
    with torch.no_grad():
        h = m.get_output_embeddings().weight
        h[IM_E] = h[EOS]


def log(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def find_data():
    for d in [os.environ.get("YUA_DATA", "")] + [os.path.dirname(p) for p in
                                                 glob.glob("/kaggle/input/**/yuamath.py", recursive=True)]:
        if d and os.path.exists(os.path.join(d, "yuamath.py")):
            return d
    return HERE


# ---------------------------------------------------------------- 토큰 (원본 sentencepiece 기준)
class Tok:
    def __init__(self, model_dir):
        import sentencepiece as spm
        self.sp = spm.SentencePieceProcessor(model_file=os.path.join(model_dir, "tokenizer.model"))
        self.blank = self.sp.PieceToId("▁")

    def enc(self, text):
        ids = self.sp.Encode(text)
        return ids[1:] if text.startswith("<|im_") and ids[:1] == [self.blank] else ids

    def chat_prompt(self, q):
        return self.enc(f"<|im_start|>user\n{q}<|im_end|><|im_start|>assistant\n")

    def build(self, q, answer):
        ctx = self.chat_prompt(q)
        body = self.enc("<|im_end|>" + answer)
        body = body[body.index(IM_E) + 1:] + [IM_E]
        return ctx + body, [-100] * len(ctx) + body

    def build_msgs(self, msgs):
        ctx = self.enc("".join(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>" for m in msgs[:-1])
                       + "<|im_start|>assistant\n")
        body = self.enc("<|im_end|>" + msgs[-1]["content"])
        body = body[body.index(IM_E) + 1:] + [IM_E]
        return ctx + body, [-100] * len(ctx) + body

    def dec(self, ids):
        return self.sp.Decode([i for i in ids if i not in STOP])


# ---------------------------------------------------------------- gen: 토큰 번호 → 토큰 번호
def cmd_gen(a):
    rows = [json.loads(x) for x in open(a.inp)]
    outs = None
    if a.backend == "vllm":
        try:
            from vllm import LLM, SamplingParams
            llm = LLM(model=a.model, dtype="float16", tensor_parallel_size=a.tp, max_model_len=a.max_len,
                      gpu_memory_utilization=0.88, enforce_eager=True, skip_tokenizer_init=True, seed=a.seed)
            sp = SamplingParams(n=a.n, temperature=a.temp, top_p=1.0, max_tokens=a.max_new,
                                stop_token_ids=STOP, detokenize=False, seed=a.seed)
            res = llm.generate([{"prompt_token_ids": r["ids"]} for r in rows], sp)
            outs = [[list(o.token_ids) for o in r.outputs] for r in res]
        except Exception as e:  # noqa: BLE001
            log("vLLM 실패 → HF 로", repr(e)[:400])
            json.dump({"vllm_error": repr(e)[:1000]}, open(a.out + ".vllm_error.json", "w"))
    if outs is None:
        outs = hf_generate(a, rows)
    with open(a.out, "w") as w:
        for r, o in zip(rows, outs):
            w.write(json.dumps({"key": r["key"], "outs": o}) + "\n")


def hf_generate(a, rows):
    import torch
    from transformers import AutoModelForCausalLM
    kw = {"torch_dtype": torch.float16, "device_map": "auto"} if torch.cuda.is_available() else {"torch_dtype": torch.float32}
    m = AutoModelForCausalLM.from_pretrained(a.model, **kw).eval()
    dev = m.get_input_embeddings().weight.device
    g = torch.Generator(device="cpu").manual_seed(a.seed)
    torch.manual_seed(a.seed)
    out = [[] for _ in rows]
    order = sorted(range(len(rows)), key=lambda i: -len(rows[i]["ids"]))
    bs = max(1, a.hf_bs // max(1, a.n))
    for b in range(0, len(order), bs):
        idx = order[b:b + bs]
        P = [rows[i]["ids"][-a.max_len:] for i in idx for _ in range(a.n)]
        L = max(map(len, P))
        x = torch.full((len(P), L), PAD, dtype=torch.long)
        am = torch.zeros_like(x)
        for j, p in enumerate(P):
            x[j, L - len(p):] = torch.tensor(p)
            am[j, L - len(p):] = 1
        kwargs = dict(max_new_tokens=a.max_new, pad_token_id=PAD, eos_token_id=STOP,
                      repetition_penalty=1.0)
        kwargs.update(do_sample=True, temperature=a.temp, top_p=1.0) if a.temp > 0 else kwargs.update(do_sample=False)
        with torch.no_grad():
            y = m.generate(input_ids=x.to(dev), attention_mask=am.to(dev), **kwargs)[:, L:].tolist()
        for j, i in enumerate(idx):
            for k in range(a.n):
                ids = y[j * a.n + k]
                cut = next((t for t, v in enumerate(ids) if v in STOP), len(ids))
                out[i].append(ids[:cut])
    del g
    return out


# ---------------------------------------------------------------- train: LoRA (Mixtral 이름)
TARGETS = ["q_proj", "k_proj", "v_proj", "o_proj", "w1", "w2", "w3"]


def cmd_train(a):
    import torch
    import torch.nn.functional as F
    from peft import LoraConfig, PeftModel, get_peft_model
    from transformers import AutoModelForCausalLM
    cuda = torch.cuda.is_available()
    kw = {"torch_dtype": torch.float16, "device_map": "auto", "max_memory": {0: "9800MiB", 1: "11GiB"}} if cuda \
        else {"torch_dtype": torch.float32}
    m = AutoModelForCausalLM.from_pretrained(a.model, **kw)
    fix_im_end(m)
    for p in m.parameters():
        p.requires_grad_(False)
    if a.adapter and os.path.exists(os.path.join(a.adapter, "adapter_config.json")):
        m = PeftModel.from_pretrained(m, a.adapter, is_trainable=True)
    else:
        m = get_peft_model(m, LoraConfig(r=a.r, lora_alpha=2 * a.r, lora_dropout=0.0, bias="none",
                                         target_modules=TARGETS))
    causal = m.base_model.model
    base, head = causal.model, causal.lm_head
    if cuda:
        base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    dev0 = base.embed_tokens.weight.device
    exs = [json.loads(x) for x in open(a.data)]
    exs = [(e["ids"][:a.max_len], e["lab"][:a.max_len]) for e in exs]
    exs = [e for e in exs if any(t != -100 for t in e[1][1:])]
    rnd = random.Random(a.seed)
    rnd.shuffle(exs)
    mbs, cur = [], []
    for e in sorted(exs, key=lambda e: len(e[0])):
        if cur and max(len(e[0]), *(len(z[0]) for z in cur)) * (len(cur) + 1) > a.tok_per_mb:
            mbs.append(cur)
            cur = []
        cur.append(e)
    if cur:
        mbs.append(cur)
    rnd.shuffle(mbs)
    params = [p for p in m.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=a.lr, weight_decay=0.0, betas=(0.9, 0.99))
    scaler = torch.amp.GradScaler("cuda", enabled=cuda)
    m.train()
    t0, step, i, run = time.time(), 0, 0, []
    total_steps = max(1, math.ceil(len(mbs) * a.epochs / a.accum))
    limit = int(len(mbs) * a.epochs)
    while i < limit and time.time() - t0 < a.seconds:
        lr = a.lr * min(1.0, (step + 1) / 10) * (0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * step / total_steps)))
        for g in opt.param_groups:
            g["lr"] = lr
        for _ in range(a.accum):
            if i >= limit:
                break
            mb = mbs[i % len(mbs)]
            i += 1
            L = max(len(e[0]) for e in mb)
            ids = torch.full((len(mb), L), PAD, dtype=torch.long)
            lab = torch.full((len(mb), L), -100, dtype=torch.long)
            am = torch.zeros_like(ids)
            for j, (x, y) in enumerate(mb):
                ids[j, :len(x)] = torch.tensor(x)
                lab[j, :len(y)] = torch.tensor(y)
                am[j, :len(x)] = 1
            h = base(input_ids=ids.to(dev0), attention_mask=am.to(dev0), use_cache=False).last_hidden_state
            tgt = lab[:, 1:].to(h.device)
            sel = tgt != -100
            hs, ts = h[:, :-1][sel], tgt[sel]
            tot = 0.0
            for c in range(0, hs.shape[0], 1024):
                lg = head(hs[c:c + 1024]).float()
                tot = tot + F.cross_entropy(lg, ts[c:c + 1024].to(lg.device), reduction="sum")
            loss = tot / max(1, ts.numel())
            if not torch.isfinite(loss):
                continue
            scaler.scale(loss / a.accum).backward()
            run.append(float(loss.detach()))
        scaler.unscale_(opt)
        torch.nn.utils.clip_grad_norm_(params, 1.0)
        scaler.step(opt)
        scaler.update()
        opt.zero_grad(set_to_none=True)
        step += 1
        if step % 10 == 0:
            log(f"train step {step} mb {i}/{limit} loss {sum(run[-40:]) / max(1, len(run[-40:])):.3f}")
    m.save_pretrained(a.out)
    json.dump({"steps": step, "mbs": i, "of": limit, "loss_end": round(sum(run[-40:]) / max(1, len(run[-40:])), 3),
               "sec": round(time.time() - t0)}, open(os.path.join(a.out, "train_stats.json"), "w"))


# ---------------------------------------------------------------- merge: LoRA 를 합쳐 저장
def cmd_merge(a):
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM
    kw = {"torch_dtype": torch.float16, "device_map": "auto"} if torch.cuda.is_available() else {"torch_dtype": torch.float32}
    m = AutoModelForCausalLM.from_pretrained(a.model, **kw)
    fix_im_end(m)
    m = PeftModel.from_pretrained(m, a.adapter).merge_and_unload()
    if os.path.exists(a.out):
        shutil.rmtree(a.out)
    m.save_pretrained(a.out, safe_serialization=True, max_shard_size="2GB")
    for f in ["tokenizer.model", "tokenizer_config.json", "special_tokens_map.json", "generation_config.json"]:
        if os.path.exists(os.path.join(a.model, f)):
            shutil.copy(os.path.join(a.model, f), os.path.join(a.out, f))


# ---------------------------------------------------------------- 옛 YUA 형식 LoRA → Mixtral 이름
_LORA_MAP = [(re.compile(r"\.mlp\.experts\.(\d+)\.gate_proj\."), r".block_sparse_moe.experts.\1.w1."),
             (re.compile(r"\.mlp\.experts\.(\d+)\.up_proj\."), r".block_sparse_moe.experts.\1.w3."),
             (re.compile(r"\.mlp\.experts\.(\d+)\.down_proj\."), r".block_sparse_moe.experts.\1.w2.")]


def adapter_to_mixtral(src, dst):
    from safetensors.torch import load_file, save_file
    os.makedirs(dst, exist_ok=True)
    sd = load_file(os.path.join(src, "adapter_model.safetensors"))
    new = {}
    for k, v in sd.items():
        for pat, rep in _LORA_MAP:
            k = pat.sub(rep, k)
        if ".mlp." in k:
            raise ValueError(f"모르는 LoRA 이름: {k}")
        new[k] = v
    save_file(new, os.path.join(dst, "adapter_model.safetensors"), metadata={"format": "pt"})
    cfg = json.load(open(os.path.join(src, "adapter_config.json")))
    tm = cfg.get("target_modules") or []
    tm = sorted({{"gate_proj": "w1", "up_proj": "w3", "down_proj": "w2"}.get(t, t) for t in tm})
    cfg["target_modules"] = tm
    cfg["base_model_name_or_path"] = ""
    json.dump(cfg, open(os.path.join(dst, "adapter_config.json"), "w"), indent=1)
    return dst


# ---------------------------------------------------------------- loop: 전체
def cmd_loop(a):
    T0 = time.time()
    out = a.out
    os.makedirs(out, exist_ok=True)
    data = find_data()
    sys.path.insert(0, data)
    import yuamath as M
    if os.environ.get("YUA_TEST_GRADE_ALL"):          # 로컬 시험용: 채점을 다 맞다고
        M.grade = lambda o, g: True
    R = {"args": vars(a), "events": []}

    def event(name, **kw):
        kw.update(name=name, t_min=round((time.time() - T0) / 60, 1))
        R["events"].append(kw)
        log("EVENT", json.dumps(kw, ensure_ascii=False))
        json.dump(R, open(os.path.join(out, "results.json"), "w"), ensure_ascii=False, indent=1)

    left = lambda: a.total_h * 3600 - (time.time() - T0)  # noqa: E731
    py = sys.executable
    me = os.path.abspath(__file__)
    if os.path.exists("/kaggle"):
        subprocess.run([py, "-m", "pip", "install", "-q", "peft>=0.13", "sentencepiece"], check=False)
        # Kaggle 기본 torchao(0.10)가 최신 peft 와 충돌 (LoRA 만들 때 ImportError) — 안 쓰니 지움
        subprocess.run([py, "-m", "pip", "uninstall", "-y", "-q", "torchao"], check=False)

    # 1) 모델 · vLLM
    if os.path.isdir(a.model):
        base = a.model
    else:
        from huggingface_hub import snapshot_download
        base = snapshot_download(a.model, local_dir="/tmp/yua_mixtral", max_workers=16)
    event("model_ready", base=base)
    vpy = py
    if a.backend == "vllm":
        venv = "/tmp/vvenv"
        if not os.path.exists(os.path.join(venv, "bin", "python")):
            t = time.time()
            subprocess.run([py, "-m", "venv", venv], check=True)
            r = subprocess.run([os.path.join(venv, "bin", "pip"), "install", "-q", f"vllm{a.vllm_spec}",
                                "sentencepiece"], capture_output=True, text=True)
            event("vllm_install", ok=r.returncode == 0, sec=round(time.time() - t), err=r.stderr[-500:])
        vpy = os.path.join(venv, "bin", "python")
        chk = subprocess.run([vpy, "-c", "import vllm, sentencepiece"], capture_output=True, text=True)
        if chk.returncode != 0:        # vLLM 못 쓰면 기본 파이썬 + HF 로 (멈추지 않게)
            event("vllm_unavailable", err=chk.stderr[-500:])
            vpy, a.backend = py, "hf"

    tok = Tok(base)

    def run(args, tag):
        t = time.time()
        r = subprocess.run(args, capture_output=True, text=True)
        tail = (r.stdout + r.stderr)[-3000:]
        with open(os.path.join(out, f"log_{tag}.txt"), "w") as w:
            w.write(r.stdout + "\n----\n" + r.stderr)
        if r.returncode != 0:
            event("phase_fail", tag=tag, tail=tail[-1500:])
            raise RuntimeError(f"{tag} 실패")
        return time.time() - t

    def gen(model_dir, rows, n, temp, tag):
        inp, o = os.path.join(out, f"gen_{tag}_in.jsonl"), os.path.join(out, f"gen_{tag}_out.jsonl")
        with open(inp, "w") as w:
            for k, r in enumerate(rows):
                w.write(json.dumps({"key": k, "ids": r}) + "\n")
        sec = run([vpy, me, "gen", "--model", model_dir, "--inp", inp, "--out", o, "--n", str(n), "--temp", str(temp),
                   "--max-new", str(a.max_new), "--backend", a.backend, "--tp", str(a.tp), "--seed", str(a.seed)],
                  "gen_" + tag)
        used = "hf" if (a.backend == "hf" or os.path.exists(o + ".vllm_error.json")) else "vllm"
        res = [None] * len(rows)
        for x in open(o):
            x = json.loads(x)
            res[x["key"]] = [tok.dec(ids) for ids in x["outs"]]
        return res, sec, used

    EVAL = [json.loads(x) for x in open(os.path.join(data, "eval_math.jsonl"))][:a.eval_n]
    POOL = [json.loads(x) for x in open(os.path.join(data, "star_pool.jsonl"))]
    SFT = [json.loads(x) for x in open(os.path.join(data, "train_sft.jsonl"))]

    def evaluate(model_dir, tag):
        outs, sec, used = gen(model_dir, [tok.chat_prompt(r["question"]) for r in EVAL], 1, 0.0, "eval_" + tag)
        ok = [M.grade(o[0], M.parse_number(r["gold"])) for o, r in zip(outs, EVAL)]
        by = {}
        for r, k in zip(EVAL, ok):
            by.setdefault(r["lang"], []).append(k)
        res = {"acc": round(100 * sum(ok) / len(ok), 1), **{f"acc_{k}": round(100 * sum(v) / len(v), 1) for k, v in by.items()},
               "answered": sum(M.answer_text(o[0]) is not None for o in outs), "sec": round(sec), "engine": used}
        event("eval_" + tag, **res)
        with open(os.path.join(out, f"samples_{tag}.jsonl"), "w", encoding="utf-8") as w:
            for r, o, k in list(zip(EVAL, outs, ok))[:30]:
                w.write(json.dumps({"q": r["question"], "gold": r["gold"], "out": o[0], "ok": k}, ensure_ascii=False) + "\n")
        return res

    # 2) 시작 어댑터 (Kaggle 1차 SFT 결과 — 옛 YUA 이름이면 Mixtral 이름으로)
    adapter = ""
    prev = a.adapter or next(iter(sorted(glob.glob("/kaggle/input/**/adapter/adapter_config.json", recursive=True))), "")
    if prev:
        prev = os.path.dirname(prev) if prev.endswith(".json") else prev
        cfg = json.load(open(os.path.join(prev, "adapter_config.json")))
        if "gate_proj" in (cfg.get("target_modules") or []):
            prev = adapter_to_mixtral(prev, os.path.join(out, "adapter_start"))
        adapter = prev
        event("adapter_start", path=adapter)
    merged = "/tmp/yua_merged"
    cur = base
    if adapter:
        sec = run([py, me, "merge", "--model", base, "--adapter", adapter, "--out", merged], "merge_r0")
        cur = merged
        event("merged", round=0, sec=round(sec))
    evaluate(cur, "r0")

    replay = []
    for r in SFT:
        try:
            ids, lab = tok.build_msgs(r["messages"])
            replay.append({"ids": ids, "lab": lab})
        except ValueError:
            pass
    rnd = random.Random(a.seed)
    for rd in range(1, a.rounds + 1):
        if left() < 3600:
            event("stop_time", round=rd)
            break
        probs = rnd.sample(POOL, min(a.star_n, len(POOL)))
        outs, sec, used = gen(cur, [tok.chat_prompt(p["question"]) for p in probs], a.k, a.temp, f"star_r{rd}")
        keep, solved = [], 0
        for p, os_ in zip(probs, outs):
            good = [o for o in os_ if M.grade(o, M.parse_number(p["gold"]))
                    and len(o[:max(o.rfind(mk) for mk in M.MARKERS)].strip()) >= 30]
            solved += bool(good)
            for o in good[:2]:
                ids, lab = tok.build(p["question"], o.strip())
                keep.append({"ids": ids, "lab": lab, "q": p["question"], "a": o.strip()})
        event("star_gen", round=rd, problems=len(probs), samples=len(probs) * a.k, kept=len(keep),
              pass_at_k=round(100 * solved / len(probs), 1), sec=round(sec), engine=used)
        if not keep:
            event("star_nothing", round=rd)
            break
        mix = keep + rnd.sample(replay, min(len(replay), int(len(keep) * a.replay / (1 - a.replay))))
        tr = os.path.join(out, f"train_r{rd}.jsonl")
        with open(tr, "w") as w:
            for e in mix:
                w.write(json.dumps({"ids": e["ids"], "lab": e["lab"]}) + "\n")
        with open(os.path.join(out, f"kept_r{rd}.jsonl"), "w", encoding="utf-8") as w:
            for e in keep[:200]:
                w.write(json.dumps({"q": e["q"], "a": e["a"]}, ensure_ascii=False) + "\n")
        new_ad = os.path.join(out, f"adapter_r{rd}")
        sec = run([py, me, "train", "--model", base, "--adapter", adapter, "--data", tr, "--out", new_ad,
                   "--seconds", str(int(min(a.train_sec, left() - 2400))), "--seed", str(a.seed + rd)], f"train_r{rd}")
        st = json.load(open(os.path.join(new_ad, "train_stats.json")))
        event("train", round=rd, examples=len(mix), **st)
        adapter = new_ad
        sec = run([py, me, "merge", "--model", base, "--adapter", adapter, "--out", merged], f"merge_r{rd}")
        cur = merged
        evaluate(cur, f"r{rd}")
    if adapter:
        shutil.copytree(adapter, os.path.join(out, "adapter"), dirs_exist_ok=True)
    event("done")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--model", required=True)
    g.add_argument("--inp", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--n", type=int, default=1)
    g.add_argument("--temp", type=float, default=0.0)
    g.add_argument("--max-new", type=int, default=384)
    g.add_argument("--max-len", type=int, default=2048)
    g.add_argument("--backend", default="vllm")
    g.add_argument("--tp", type=int, default=2)
    g.add_argument("--hf-bs", type=int, default=32)
    g.add_argument("--seed", type=int, default=0)
    t = sub.add_parser("train")
    t.add_argument("--model", required=True)
    t.add_argument("--adapter", default="")
    t.add_argument("--data", required=True)
    t.add_argument("--out", required=True)
    t.add_argument("--seconds", type=float, default=3 * 3600)
    t.add_argument("--epochs", type=float, default=1.0)
    t.add_argument("--lr", type=float, default=1e-4)
    t.add_argument("--r", type=int, default=8)
    t.add_argument("--accum", type=int, default=4)
    t.add_argument("--tok-per-mb", type=int, default=3072)
    t.add_argument("--max-len", type=int, default=768)
    t.add_argument("--seed", type=int, default=0)
    m = sub.add_parser("merge")
    m.add_argument("--model", required=True)
    m.add_argument("--adapter", required=True)
    m.add_argument("--out", required=True)
    lp = sub.add_parser("loop")
    lp.add_argument("--model", default="jungwon-ai/YUA-MoE-9.45B-step27500-mixtral")
    lp.add_argument("--adapter", default="")
    lp.add_argument("--out", default="/kaggle/working")
    lp.add_argument("--backend", default="vllm")
    lp.add_argument("--vllm-spec", default="")
    lp.add_argument("--tp", type=int, default=2)
    lp.add_argument("--rounds", type=int, default=4)
    lp.add_argument("--k", type=int, default=8)
    lp.add_argument("--star-n", type=int, default=600)
    lp.add_argument("--temp", type=float, default=0.8)
    lp.add_argument("--replay", type=float, default=0.3)
    lp.add_argument("--eval-n", type=int, default=250)
    lp.add_argument("--max-new", type=int, default=384)
    lp.add_argument("--train-sec", type=float, default=1800)
    lp.add_argument("--total-h", type=float, default=11.0)
    lp.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    {"gen": cmd_gen, "train": cmd_train, "merge": cmd_merge, "loop": cmd_loop}[a.cmd](a)


if __name__ == "__main__":
    main()
