"""YUA 자가개선 (Kaggle T4x2) — 한 파일로 SFT·STaR 라운드 모두.

MODE=sft  : 기본 점수 → LoRA SFT(시간 예산) → 점수 → 어댑터 저장
MODE=star : 이전 어댑터 이어받아 [문제 K번 풀기 → 코드 채점 → 맞은 풀이만 학습 → 점수] 반복

점수 = eval_math 250문제 (학습에 안 쓴 문제, 정답 숫자 코드 채점, 그리디).
"""
import glob, json, math, os, random, subprocess, sys, time

T0 = time.time()
CFG = {
    "MODE": "sft",
    "TOTAL_H": 6.0,          # 노트북 전체 상한 (Kaggle 12시간 안)
    "SFT_TRAIN_H": 4.0,      # SFT 학습 시간
    "MAXLEN": 768,
    "TOK_PER_MB": 3072,      # 마이크로배치 토큰 상한
    "ACCUM": 4,
    "LR": 2e-4,
    "R": 8,
    "EVAL_N": 250,
    "EVAL_MAXNEW": 384,
    "GEN_BS": 24,
    "STAR_ROUNDS": 3,
    "STAR_K": 4,
    "STAR_N": 400,           # 라운드마다 푸는 문제 수
    "STAR_TEMP": 0.7,
    "STAR_REPLAY": 0.3,      # 맞은 풀이 학습에 섞을 원래 SFT 비율 (잊어버림 방지)
    "BASE_EVAL": True,
    "MODEL": "jungwon-ai/YUA-MoE-9.45B-step27500",
    "LOCAL_MODEL": "",       # 시험용(로컬 작은 모델)
    "PREV": "",              # 이전 어댑터 폴더 (비면 /kaggle/input 에서 찾음)
}
for k in CFG:  # 환경변수로 덮기 (로컬 시험)
    if os.environ.get("YUA_" + k):
        v = os.environ["YUA_" + k]
        CFG[k] = type(CFG[k])(v) if not isinstance(CFG[k], bool) else v == "1"
OUT = os.environ.get("YUA_OUT", "/kaggle/working")
os.makedirs(OUT, exist_ok=True)
RESULTS = {"cfg": CFG, "events": []}


def log(*a):
    print(f"[{(time.time() - T0) / 60:6.1f}m]", *a, flush=True)


def left_sec():
    return CFG["TOTAL_H"] * 3600 - (time.time() - T0)


def save_results():
    json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), ensure_ascii=False, indent=1)


def event(name, **kw):
    kw.update(name=name, t_min=round((time.time() - T0) / 60, 1))
    RESULTS["events"].append(kw)
    log("EVENT", json.dumps(kw, ensure_ascii=False))
    save_results()


if not CFG["LOCAL_MODEL"]:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "peft>=0.13", "sentencepiece"], check=False)
    # Kaggle 기본 torchao(0.10)가 최신 peft 와 안 맞아 LoRA 만들 때 ImportError (2026-12-14 실측) — 안 쓰니 지움
    subprocess.run([sys.executable, "-m", "pip", "uninstall", "-y", "-q", "torchao"], check=False)
    subprocess.run(["bash", "-c", "nvidia-smi --query-gpu=name,memory.total --format=csv; df -h /tmp /kaggle/working | tail -2; free -g | head -2"])

import torch  # noqa: E402
import torch.nn.functional as F  # noqa: E402
import sentencepiece as spm  # noqa: E402

DATA = os.environ.get("YUA_DATA") or os.path.dirname(glob.glob("/kaggle/input/**/yuamath.py", recursive=True)[0])
sys.path.insert(0, DATA)
import yuamath as M  # noqa: E402
if os.environ.get("YUA_TEST_GRADE_ALL"):
    M.grade = lambda o, g: True

rnd = random.Random(0)
torch.manual_seed(0)

# ---------------------------------------------------------------- 모델
if CFG["LOCAL_MODEL"]:
    PATH = CFG["LOCAL_MODEL"]
else:
    from huggingface_hub import snapshot_download
    PATH = snapshot_download(CFG["MODEL"], local_dir="/tmp/yua", max_workers=16)
    log("받음", PATH)
from transformers import AutoModelForCausalLM  # noqa: E402
from peft import LoraConfig, PeftModel, get_peft_model  # noqa: E402

if CFG["LOCAL_MODEL"]:
    _dt = torch.float16 if os.environ.get("YUA_LOCAL_FP16") else torch.float32   # 로컬에서도 Kaggle 처럼 fp16 시험
    model = AutoModelForCausalLM.from_pretrained(PATH, trust_remote_code=True, torch_dtype=_dt)
else:
    model = AutoModelForCausalLM.from_pretrained(
        PATH, trust_remote_code=True, torch_dtype=torch.float16, device_map="auto",
        max_memory={0: "9800MiB", 1: "11GiB"})
    log("기기 배치", sorted(set(map(str, getattr(model, "hf_device_map", {}).values()))))
for p in model.parameters():
    p.requires_grad_(False)
sp = spm.SentencePieceProcessor(model_file=os.path.join(PATH, "tokenizer.model"))
IM_S, IM_E, EOS, PAD = 4, 5, 2, 3
STOP = (IM_E, EOS, 0, 1, PAD, IM_S)   # 이 중 하나가 나오면 그 답은 끝

# <|im_start|>·<|im_end|> 는 사전학습 때 한 번도 정답으로 안 나와서, 출력 줄(lm_head)이 <unk>·<s>·<pad> 와
# 방향·크기가 똑같다 (코사인 1.0). 그대로 두면 im_end 를 내야 할 때 5개가 동점 → 멈추지 못하고 계속 씀.
# LoRA 는 lm_head 를 안 건드리니, 학습된 </s> 출력 줄을 im_end 에 복사해 '끝' 으로 시작하게 한다.
def fix_im_end(m):
    with torch.no_grad():
        h = m.get_output_embeddings().weight
        h[IM_E] = h[EOS]


fix_im_end(model)

prev = CFG["PREV"] or next(iter(sorted(glob.glob("/kaggle/input/**/adapter/adapter_config.json", recursive=True))), "")
if prev:
    prev = os.path.dirname(prev) if prev.endswith(".json") else prev
    model = PeftModel.from_pretrained(model, prev, is_trainable=True)
    log("이전 어댑터 이어받음", prev)
else:
    model = get_peft_model(model, LoraConfig(
        r=CFG["R"], lora_alpha=2 * CFG["R"], lora_dropout=0.0, bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]))
CAUSAL = model.base_model.model           # YuaForCausalLM (LoRA 끼워진)
BASE, HEAD = CAUSAL.model, CAUSAL.lm_head
DEV0 = BASE.embed_tokens.weight.device
ntrain = sum(p.numel() for p in model.parameters() if p.requires_grad)
event("model_ready", trainable_M=round(ntrain / 1e6, 1), prev=bool(prev))


# ---------------------------------------------------------------- 글자 ↔ 토큰
# 표준 도구(HF slow 토크나이저·vLLM·chat_template)와 똑같이 숫자로 바꿔야 학습한 대로 돌아감.
# 질문 부분 = 추론 때 chat_template 이 만드는 것과 글자 하나까지 같게(통째 변환),
# 답 부분 = 'assistant\n' 뒤에 모델이 이어 쓰는 그대로(특수 토큰 뒤 → 앞 띄어쓰기 표시 없음).
# transformers 버전과 무관하게 원본 sentencepiece 로 직접 (Kaggle 의 transformers 5.x 엔 sentencepiece 파일로
# LlamaTokenizer 를 만드는 길이 없어짐 — 2026-12-14 실측 ValueError). 규칙: 통째 변환, 특수 토큰으로 시작하면
# 맨 앞 외톨이 '▁' 제외 = HF slow(add_prefix_space) 와 대화 505개 전부 같음(실측).
_BLANK = sp.PieceToId("▁")


def enc(t):
    ids = sp.Encode(t)
    return ids[1:] if t.startswith("<|im_") and ids[:1] == [_BLANK] else ids


def render(msgs, gen=False):
    s = "".join(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>" for m in msgs)
    return s + ("<|im_start|>assistant\n" if gen else "")


def enc_after_special(t):
    ids = enc("<|im_end|>" + t)
    return ids[ids.index(IM_E) + 1:]


def enc_original(t):
    """사전학습 때 쓴 sentencepiece 원본 변환 (특수 토큰으로 시작하면 맨 앞 외톨이 '▁' 제외)."""
    ids = sp.Encode(t)
    return ids[1:] if t.startswith("<|im_") and ids[:1] == [sp.PieceToId("▁")] else ids


def build(msgs):
    """마지막 assistant 답만 학습 (앞 대화는 문맥)."""
    ctx = enc(render(msgs[:-1], gen=True))
    body = enc_after_special(msgs[-1]["content"]) + [IM_E]
    return ctx + body, [-100] * len(ctx) + body


def chat_prompt(q):
    return enc(render([{"role": "user", "content": q}], gen=True))


SHOTS = {}


def fewshot_prompt(q, lang):
    shots = SHOTS[lang]
    s = "".join(f"Question: {a}\nAnswer: {b}\n\n" for a, b in shots)
    return enc(s + f"Question: {q}\nAnswer:")


# ---------------------------------------------------------------- 생성 (배치, 왼쪽 채움)
@torch.no_grad()
def generate(prompts, max_new, temp=0.0, stop_text=None):
    model.eval()
    from transformers.cache_utils import DynamicCache
    outs = [None] * len(prompts)
    order = sorted(range(len(prompts)), key=lambda i: -len(prompts[i]))
    bs = CFG["GEN_BS"]
    for b in range(0, len(order), bs):
        idx = order[b:b + bs]
        P = [prompts[i][-(CFG["MAXLEN"]):] for i in idx]
        L = max(map(len, P))
        x = torch.full((len(P), L), PAD, dtype=torch.long)
        am = torch.zeros((len(P), L), dtype=torch.long)
        for j, p in enumerate(P):
            x[j, L - len(p):] = torch.tensor(p)
            am[j, L - len(p):] = 1
        x, am = x.to(DEV0), am.to(DEV0)
        cache = DynamicCache()
        gen = [[] for _ in P]
        done = torch.zeros(len(P), dtype=torch.bool, device=DEV0)
        for step in range(max_new):
            h = BASE(input_ids=x, attention_mask=am, past_key_values=cache, use_cache=True).last_hidden_state[:, -1]
            lg = HEAD(h).float()
            if temp > 0:
                nxt = torch.multinomial(torch.softmax(lg / temp, -1), 1)[:, 0]
            else:
                nxt = lg.argmax(-1)
            nxt = nxt.to(DEV0)
            nxt = torch.where(done, torch.full_like(nxt, PAD), nxt)
            for j in range(len(P)):
                if not done[j]:
                    gen[j].append(int(nxt[j]))
            for s in STOP:
                done |= nxt == s
            if stop_text and step % 16 == 15:
                for j in range(len(P)):
                    if not done[j] and stop_text in sp.Decode(gen[j]):
                        done[j] = True
            if bool(done.all()):
                break
            x = nxt[:, None]
            am = torch.cat([am, torch.ones_like(am[:, :1])], 1)
        for j, i in enumerate(idx):
            cut = next((k for k, g in enumerate(gen[j]) if g in STOP), len(gen[j]))
            t = sp.Decode(gen[j][:cut])
            if stop_text and stop_text in t:
                t = t.split(stop_text)[0]
            outs[i] = t
    return outs


def evaluate(tag, fewshot=False):
    t = time.time()
    rows = EVAL[:CFG["EVAL_N"]]
    if fewshot:
        prompts = [fewshot_prompt(r["question"], r["lang"]) for r in rows]
        outs = generate(prompts, CFG["EVAL_MAXNEW"], 0.0, stop_text="Question:")  # 줄바꿈은 공백으로 바뀌어 나옴
    else:
        outs = generate([chat_prompt(r["question"]) for r in rows], CFG["EVAL_MAXNEW"], 0.0)
    ok = [M.grade(o, M.parse_number(r["gold"])) for o, r in zip(outs, rows)]
    by = {}
    for r, k in zip(rows, ok):
        by.setdefault(r["lang"], []).append(k)
    has_ans = sum(M.answer_text(o) is not None for o in outs)
    res = {"acc": round(100 * sum(ok) / len(ok), 1),
           **{f"acc_{l}": round(100 * sum(v) / len(v), 1) for l, v in by.items()},
           "answered": has_ans, "n": len(ok), "sec": round(time.time() - t)}
    event("eval_" + tag, **res)
    with open(os.path.join(OUT, f"samples_{tag}.jsonl"), "w", encoding="utf-8") as w:
        for r, o, k in list(zip(rows, outs, ok))[:40]:
            w.write(json.dumps({"q": r["question"], "gold": r["gold"], "out": o, "ok": k}, ensure_ascii=False) + "\n")
    return res


# ---------------------------------------------------------------- 학습
def micro_batches(examples):
    exs = examples[:]
    rnd.shuffle(exs)
    out = []
    for c in range(0, len(exs), 128):
        chunk = sorted(exs[c:c + 128], key=lambda e: len(e[0]))
        cur = []
        for e in chunk:
            mx = max([len(e[0])] + [len(z[0]) for z in cur])
            if cur and mx * (len(cur) + 1) > CFG["TOK_PER_MB"]:
                out.append(cur)
                cur = []
            cur.append(e)
        if cur:
            out.append(cur)
    rnd.shuffle(out)
    return out


def mb_loss(mb):
    L = max(len(e[0]) for e in mb)
    ids = torch.full((len(mb), L), PAD, dtype=torch.long)
    lab = torch.full((len(mb), L), -100, dtype=torch.long)
    am = torch.zeros((len(mb), L), dtype=torch.long)
    for j, (a, b) in enumerate(mb):
        ids[j, :len(a)] = torch.tensor(a)
        lab[j, :len(b)] = torch.tensor(b)
        am[j, :len(a)] = 1
    h = BASE(input_ids=ids.to(DEV0), attention_mask=am.to(DEV0), use_cache=False).last_hidden_state
    tgt = lab[:, 1:].to(h.device)
    sel = tgt != -100
    hs, ts = h[:, :-1][sel], tgt[sel]
    tot = 0.0
    for c in range(0, hs.shape[0], 1024):
        lg = HEAD(hs[c:c + 1024]).float()
        tot = tot + F.cross_entropy(lg, ts[c:c + 1024].to(lg.device), reduction="sum")
    return tot / max(1, ts.numel()), ts.numel()


def train(examples, seconds, tag, max_epochs=1.0):
    model.train()
    BASE.gradient_checkpointing = not CFG["LOCAL_MODEL"]
    params = [p for p in model.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=CFG["LR"], weight_decay=0.0, betas=(0.9, 0.99))
    scaler = torch.amp.GradScaler("cuda", enabled=torch.cuda.is_available())
    mbs = micro_batches(examples)
    limit = int(len(mbs) * max_epochs)
    t0, step, seen_tok, run, i = time.time(), 0, 0, [], 0
    last_save = time.time()
    while i < limit:
        el = time.time() - t0
        if el > seconds:
            break
        frac = min(1.0, max(el / seconds, i / max(1, limit)))
        lr = CFG["LR"] * min(1.0, (step + 1) / 20) * (0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * frac)))
        for g in opt.param_groups:
            g["lr"] = lr
        for _ in range(CFG["ACCUM"]):
            if i >= limit:
                break
            loss, n = mb_loss(mbs[i])
            i += 1
            if not torch.isfinite(loss):
                log("loss 비정상 — 건너뜀", float(loss))
                continue
            scaler.scale(loss / CFG["ACCUM"]).backward()
            run.append(float(loss))
            seen_tok += n
        scaler.unscale_(opt)
        torch.nn.utils.clip_grad_norm_(params, 1.0)
        scaler.step(opt)
        scaler.update()
        opt.zero_grad(set_to_none=True)
        step += 1
        if step % 10 == 0:
            log(f"{tag} step {step} mb {i}/{limit} loss {sum(run[-40:]) / max(1, len(run[-40:])):.3f} "
                f"lr {lr:.2e} tok/s {seen_tok / (time.time() - t0):.0f}")
        if time.time() - last_save > 1800:
            model.save_pretrained(os.path.join(OUT, "adapter"))
            last_save = time.time()
    model.save_pretrained(os.path.join(OUT, "adapter"))
    event("train_" + tag, steps=step, mbs=i, of=len(mbs), label_tok=seen_tok,
          loss_end=round(sum(run[-40:]) / max(1, len(run[-40:])), 3), sec=round(time.time() - t0))
    model.eval()


def to_examples(rows):
    exs = []
    for r in rows:
        a, b = build(r["messages"])
        a, b = a[:CFG["MAXLEN"]], b[:CFG["MAXLEN"]]
        if any(x != -100 for x in b[1:]):
            exs.append((a, b))
    return exs


# ---------------------------------------------------------------- 데이터
def jl(name):
    return [json.loads(x) for x in open(os.path.join(DATA, name), encoding="utf-8")]


EVAL, POOL, SFT = jl("eval_math.jsonl"), jl("star_pool.jsonl"), jl("train_sft.jsonl")
for lang in ("en", "ko"):
    ms = [r for r in SFT if r["kind"] == "math" and r["lang"] == lang and len(r["messages"]) == 2
          and len(r["messages"][1]["content"]) < 500 and M.answer_text(r["messages"][1]["content"])]
    SHOTS[lang] = [(m["messages"][0]["content"], m["messages"][1]["content"].replace("<think>", "").replace("</think>", ""))
                   for m in ms[:2]]
log("데이터", len(SFT), len(POOL), len(EVAL))

# ---------------------------------------------------------------- 실행
def reasoning(o):
    """정답 줄 앞의 풀이 부분 — 풀이 없이 답만 찍은 건 학습에 안 넣음."""
    cut = max(o.rfind(m) for m in M.MARKERS)
    return (o[:cut] if cut >= 0 else o).strip()


def selftest():
    """틀린 코드로 GPU 시간 날리지 않게: 시작하자마자 확인. 실패하면 멈춤."""
    qs = ["The capital of France is", "def is_prime(n):", "한국의 수도는", "1 + 1 ="]
    raw = [enc(q) for q in qs]
    one = []
    bs = CFG["GEN_BS"]
    CFG["GEN_BS"] = 1
    for p in raw:
        one += generate([p], 12)
    CFG["GEN_BS"] = bs
    many = generate(raw, 12)
    match = sum(a == b for a, b in zip(one, many))
    # 손실: 내 부분 계산 == 모델 공식 손실(모든 토큰 학습일 때)
    ids = torch.tensor([enc("The quick brown fox jumps over the lazy dog. " * 4)])
    with torch.no_grad():
        model.eval()
        ref = CAUSAL(input_ids=ids.to(DEV0), labels=ids.to(DEV0)).loss.float().item()
        mine, _ = mb_loss([(ids[0].tolist(), ids[0].tolist())])
    # 위치 정보(RoPE) 정상인지: transformers 5.x 에서 버퍼가 쓰레기로 남아 꺼졌던 적 있음 (2026-12-14)
    rot = BASE.layers[0].self_attn.rotary_emb
    hd = rot.dim
    want = 1.0 / (500000.0 ** (torch.arange(0, hd, 2, dtype=torch.float32) / hd))
    cos, _ = rot(torch.zeros(1), torch.tensor([[1]], device=DEV0))
    rope_ok = torch.allclose(cos[0, 0, :hd // 2].float().cpu(), want.cos(), atol=1e-3)
    q0 = "3 더하기 4는?"
    full, _ = build([{"role": "user", "content": q0}, {"role": "assistant", "content": "<think>3+4=7</think> Final answer: 7"}])
    prompt_ok = full[:len(chat_prompt(q0))] == chat_prompt(q0)
    orig_ok = all(enc(t) == enc_original(t) for t in
                  ["The capital of France is", "한국의 수도는\n서울", render([{"role": "user", "content": q0}], gen=True)])
    event("selftest", rope_ok=bool(rope_ok), prompt_matches_training=prompt_ok, same_as_pretrain_tokenizer=orig_ok, batch_equals_solo=f"{match}/{len(qs)}", loss_ref=round(ref, 4), loss_mine=round(float(mine), 4),
          samples=dict(zip(qs, one)))
    assert abs(ref - float(mine)) < 0.03, "손실 계산 불일치"
    assert match >= len(qs) - 1, "묶음 생성 ≠ 하나씩 생성"   # fp16 반올림으로 1개 정도는 갈릴 수 있음
    assert math.isfinite(ref), "손실 NaN (fp16 넘침?)"
    assert prompt_ok, "학습 앞부분 ≠ 추론 질문"
    assert rope_ok, "위치 정보(RoPE) 고장"
    if not CFG["LOCAL_MODEL"]:     # 진짜 모델이면 '프랑스 수도' 정도는 맞혀야 함 (깨진 변환·설정 잡기)
        assert "Paris" in one[0], f"진짜 모델 출력 이상: {one[0]!r}"
    assert orig_ok, "토큰 변환이 사전학습 원본과 다름"


try:
    selftest()
    if CFG["MODE"] == "sft":
        if CFG["BASE_EVAL"]:
            try:
                evaluate("base_fewshot", fewshot=True)
            except Exception as e:  # 점수 재기 실패해도 학습은 계속
                event("eval_fail", err=repr(e)[:300])
        sft_ex = to_examples(SFT)
        event("sft_data", examples=len(sft_ex), tokens=sum(len(a) for a, _ in sft_ex))
        train(sft_ex, min(CFG["SFT_TRAIN_H"] * 3600, left_sec() - 1800), "sft")
        evaluate("after_sft")
    elif CFG["MODE"] == "star":
        evaluate("star_r0")
        sft_ex = to_examples(SFT)
        for rnd_i in range(1, CFG["STAR_ROUNDS"] + 1):
            if left_sec() < 3600:
                event("stop_time", round=rnd_i)
                break
            probs = rnd.sample(POOL, min(CFG["STAR_N"], len(POOL)))
            prompts = [chat_prompt(p["question"]) for p in probs for _ in range(CFG["STAR_K"])]
            t = time.time()
            outs = generate(prompts, CFG["EVAL_MAXNEW"], CFG["STAR_TEMP"])
            keep, solved = [], set()
            for j, o in enumerate(outs):
                p = probs[j // CFG["STAR_K"]]
                if M.grade(o, M.parse_number(p["gold"])) and len(reasoning(o)) >= 30:
                    if sum(1 for q, _ in keep if q is p) < 2:   # 문제당 맞은 풀이 최대 2개
                        keep.append((p, o))
                    solved.add(j // CFG["STAR_K"])
            new = [{"messages": [{"role": "user", "content": p["question"]}, {"role": "assistant", "content": o.strip()}]}
                   for p, o in keep]
            ex = to_examples(new)
            ex += rnd.sample(sft_ex, min(len(sft_ex), int(len(ex) * CFG["STAR_REPLAY"] / (1 - CFG["STAR_REPLAY"]))))
            event("star_gen", round=rnd_i, problems=len(probs), samples=len(outs), correct_samples=len(keep),
                  solved=len(solved), pass_at_k=round(100 * len(solved) / len(probs), 1), sec=round(time.time() - t))
            with open(os.path.join(OUT, f"star_r{rnd_i}_kept.jsonl"), "w", encoding="utf-8") as w:
                for r in new[:200]:
                    w.write(json.dumps(r, ensure_ascii=False) + "\n")
            if not keep:
                event("star_nothing", round=rnd_i)
                break
            train(ex, min(left_sec() - 1500, 3 * 3600), f"star_r{rnd_i}", max_epochs=1.0)
            evaluate(f"star_r{rnd_i}")
except Exception as e:
    import traceback
    traceback.print_exc()
    event("crash", err=repr(e)[:500])
    try:
        model.save_pretrained(os.path.join(OUT, "adapter_crash"))
    except Exception:
        pass
event("done")
