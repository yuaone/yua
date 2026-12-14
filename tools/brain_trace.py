"""YUA 뇌 지도 기록기 — 글자 하나 만들 때마다 모델 속을 전부 적는다.

적는 것 (글자마다, 32층 전부):
  - experts : 층마다 라우터가 8명 전문가에게 준 확률 (위 2명이 실제로 일함)
  - lens    : 그 층까지의 생각을 바로 말로 바꾸면 무슨 낱말인지 (logit lens, 위 3개)
  - attn    : 그 층이 앞의 어느 글자를 가장 많이 봤는지 (머리 평균, 위 3개)
  - final   : 실제로 고른 글자와 후보 5개 확률

모델은 Mixtral 형식 폴더(tools/export_mixtral.py 결과)를 mmap 으로 읽는다.
19GB 를 RAM 에 다 올리지 않고, 쓰는 전문가만 운영체제가 그때그때 읽어 온다 → RAM 16GB CPU 에서도 됨.
계산은 HF Mixtral 과 같은 식 (RMSNorm·RoPE·GQA·top-2 라우팅, 위 2명 가중치 다시 합 1) — --check 로 HF 와 숫자 비교.

  python tools/brain_trace.py MODEL_DIR out.json --prompt "프랑스의 수도는?" --prompt "raw:The capital of France is" [--max-new 48]
  (raw: 로 시작하면 대화 틀 없이 글을 그대로 이어 씀)
  python tools/brain_trace.py MODEL_DIR --check        # HF Mixtral 2층과 logits 비교
"""
import argparse, json, math, mmap, os, struct, sys, time
import torch

IM_S, IM_E, EOS, PAD = 4, 5, 2, 3
DT = {"BF16": torch.bfloat16, "F16": torch.float16, "F32": torch.float32}


def open_st(path):
    """safetensors 파일을 복사 없이 mmap 텐서로."""
    f = open(path, "rb")
    n = struct.unpack("<Q", f.read(8))[0]
    head = json.loads(f.read(n))
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY)
    base = 8 + n
    out = {}
    for k, v in head.items():
        if k == "__metadata__":
            continue
        a, b = v["data_offsets"]
        t = torch.frombuffer(mm, dtype=DT[v["dtype"]], count=(b - a) // DT[v["dtype"]].itemsize, offset=base + a)
        out[k] = t.view(v["shape"])
    return out


class Brain:
    def __init__(self, d, n_layers=None):
        self.cfg = json.load(open(os.path.join(d, "config.json")))
        c = self.cfg
        self.L = n_layers or c["num_hidden_layers"]
        self.H, self.KV, self.hd = c["num_attention_heads"], c["num_key_value_heads"], c.get("head_dim") or c["hidden_size"] // c["num_attention_heads"]
        self.E, self.K, self.eps = c["num_local_experts"], c["num_experts_per_tok"], c["rms_norm_eps"]
        w = {}
        w.update(open_st(os.path.join(d, "model-embed.safetensors")))
        w.update(open_st(os.path.join(d, "model-head.safetensors")))
        for i in range(self.L):
            w.update(open_st(os.path.join(d, f"model-layer-{i:02d}.safetensors")))
        self.w = w
        # 작은 것(어텐션·라우터·정규화)은 float32 로 미리, 전문가·임베딩·머리는 mmap bf16 그대로
        self.f32 = {}
        for i in range(self.L):
            p = f"model.layers.{i}."
            for k in ("self_attn.q_proj.weight", "self_attn.k_proj.weight", "self_attn.v_proj.weight", "self_attn.o_proj.weight",
                      "block_sparse_moe.gate.weight", "input_layernorm.weight", "post_attention_layernorm.weight"):
                self.f32[p + k] = w[p + k].float()
        self.norm = w["model.norm.weight"].float()
        self.head = w["lm_head.weight"]
        inv = 1.0 / (c["rope_theta"] ** (torch.arange(0, self.hd, 2, dtype=torch.float32) / self.hd))
        self.inv = inv
        self.reset()

    def reset(self):
        self.kc = [None] * self.L
        self.vc = [None] * self.L
        self.pos = 0

    def rms(self, x, g):
        return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps) * g

    def rope(self, x, pos):  # x [T, h, d]
        f = pos.float()[:, None] * self.inv[None]
        e = torch.cat([f, f], -1)
        cos, sin = e.cos()[:, None], e.sin()[:, None]
        h = x.shape[-1] // 2
        rot = torch.cat([-x[..., h:], x[..., :h]], -1)
        return x * cos + rot * sin

    def expert(self, i, e, x):
        p = f"model.layers.{i}.block_sparse_moe.experts.{e}."
        xb = x.to(torch.bfloat16)
        a = torch.nn.functional.linear(xb, self.w[p + "w1.weight"]).float()
        b = torch.nn.functional.linear(xb, self.w[p + "w3.weight"]).float()
        h = (torch.nn.functional.silu(a) * b).to(torch.bfloat16)
        return torch.nn.functional.linear(h, self.w[p + "w2.weight"]).float()

    @torch.no_grad()
    def step(self, ids, trace=True):
        """ids 를 이어서 넣고, 마지막 글자의 logits 와 (trace 면) 속 기록을 돌려줌."""
        T = len(ids)
        pos = torch.arange(self.pos, self.pos + T)
        x = self.w["model.embed_tokens.weight"][torch.tensor(ids)].float()
        rec = {"experts": [], "attn": [], "resid": []}
        for i in range(self.L):
            p = f"model.layers.{i}."
            g = self.f32
            h = self.rms(x, g[p + "input_layernorm.weight"])
            q = (h @ g[p + "self_attn.q_proj.weight"].T).view(T, self.H, self.hd)
            k = (h @ g[p + "self_attn.k_proj.weight"].T).view(T, self.KV, self.hd)
            v = (h @ g[p + "self_attn.v_proj.weight"].T).view(T, self.KV, self.hd)
            q, k = self.rope(q, pos), self.rope(k, pos)
            if self.kc[i] is not None:
                k = torch.cat([self.kc[i], k]); v = torch.cat([self.vc[i], v])
            self.kc[i], self.vc[i] = k, v
            S = k.shape[0]
            rep = self.H // self.KV
            kk = k.repeat_interleave(rep, 1).transpose(0, 1)  # [H,S,d]
            vv = v.repeat_interleave(rep, 1).transpose(0, 1)
            sc = (q.transpose(0, 1) @ kk.transpose(1, 2)) / math.sqrt(self.hd)  # [H,T,S]
            mask = torch.ones(T, S, dtype=torch.bool).tril(S - T)
            sc = sc.masked_fill(~mask, float("-inf"))
            att = sc.softmax(-1)
            o = (att @ vv).transpose(0, 1).reshape(T, -1)
            x = x + o @ g[p + "self_attn.o_proj.weight"].T
            h = self.rms(x, g[p + "post_attention_layernorm.weight"])
            logits_r = h @ g[p + "block_sparse_moe.gate.weight"].T  # [T,E]
            pr = logits_r.softmax(-1)
            tw, ti = pr.topk(self.K, -1)
            tw = tw / tw.sum(-1, keepdim=True)
            out = torch.zeros_like(h)
            for e in range(self.E):
                sel = (ti == e).nonzero()
                if len(sel) == 0:
                    continue
                rows, slot = sel[:, 0], sel[:, 1]
                out[rows] += tw[rows, slot, None] * self.expert(i, e, h[rows])
            x = x + out
            if trace:
                rec["experts"].append(pr[-1])
                rec["attn"].append(att[:, -1].mean(0))  # 마지막 글자가 앞을 본 정도 (머리 평균)
                rec["resid"].append(x[-1].clone())
        self.pos += T
        hn = self.rms(x[-1:], self.norm)
        logits = torch.nn.functional.linear(hn.to(torch.bfloat16), self.head).float()[0]
        if trace:
            R = torch.stack(rec["resid"])  # [L, D]
            lens = torch.nn.functional.linear(self.rms(R, self.norm).to(torch.bfloat16), self.head).float().softmax(-1)
            rec["lens"] = lens.topk(3, -1)
        return logits, rec


def piece(sp, i):
    if i in (IM_S, IM_E, EOS, 1, PAD):
        return {IM_S: "<|im_start|>", IM_E: "<|im_end|>", EOS: "</s>", 1: "<s>", PAD: "<pad>"}[i]
    return sp.IdToPiece(i).replace("▁", " ")


def trace_prompt(br, sp, prompt, max_new=48, rep_pen=1.1, chat=True):
    br.reset()
    text = f"<|im_start|>user\n{prompt}<|im_end|><|im_start|>assistant\n" if chat else prompt
    ids = sp.Encode(text)
    if text.startswith("<|im_") and ids[:1] == [sp.PieceToId("▁")]:
        ids = ids[1:]
    toks = [{"t": piece(sp, i), "id": i, "p": 1} for i in ids]
    steps = []
    logits, rec = br.step(ids)
    seen = list(ids)
    for n in range(max_new):
        lg = logits.clone()
        for i in set(seen):
            lg[i] = lg[i] / rep_pen if lg[i] > 0 else lg[i] * rep_pen
        prob = lg.softmax(-1)
        top = prob.topk(5)
        nxt = int(top.indices[0])
        lv, li = rec["lens"]
        S = len(rec["attn"][0])
        steps.append({
            "experts": [[round(float(v), 3) for v in e] for e in rec["experts"]],
            "lens": [[[piece(sp, int(li[l, j])), round(float(lv[l, j]), 3)] for j in range(3)] for l in range(br.L)],
            "attn": [[[int(j), round(float(a[j]), 3)] for j in a.topk(min(3, S)).indices] for a in rec["attn"]],
            "final": [[piece(sp, int(i)), round(float(p), 4)] for p, i in zip(top.values, top.indices)],
        })
        toks.append({"t": piece(sp, nxt), "id": nxt, "p": 0})
        if nxt in (IM_E, EOS):
            break
        seen.append(nxt)
        logits, rec = br.step([nxt])
    answer = sp.Decode([t["id"] for t in toks if not t["p"] and t["id"] not in (IM_E, EOS)])
    return {"prompt": prompt if chat else prompt + " …", "tokens": toks, "steps": steps, "answer": answer}


def check(d):
    """HF Mixtral(2층) 과 logits 비교 — 계산식이 같은지."""
    from transformers import MixtralConfig, MixtralForCausalLM
    from safetensors.torch import load_file
    L = 2
    br = Brain(d, n_layers=L)
    cfg = MixtralConfig(**{k: v for k, v in br.cfg.items() if k not in ("architectures", "torch_dtype")})
    cfg.num_hidden_layers = L
    m = MixtralForCausalLM(cfg).float().eval()
    sd = {}
    for f in ["model-embed.safetensors", "model-head.safetensors"] + [f"model-layer-{i:02d}.safetensors" for i in range(L)]:
        sd.update(load_file(os.path.join(d, f)))
    miss = m.load_state_dict({k: v.float() for k, v in sd.items()}, strict=False)
    print("missing:", [k for k in miss.missing_keys][:5], "unexpected:", miss.unexpected_keys[:5])
    ids = [4, 1205, 13, 9876, 552, 33, 5, 4, 77, 501]
    with torch.no_grad():
        ref = m(torch.tensor([ids])).logits[0].float()
    br.reset()
    # 한 번에 넣기 + 하나씩 넣기(캐시) 둘 다 확인
    a, _ = br.step(ids[:-3], trace=False)
    b, _ = br.step(ids[-3:-1], trace=False)
    c, rec = br.step(ids[-1:])
    for name, got, want in (("prefill", a, ref[len(ids) - 4]), ("cache2", b, ref[-2]), ("cache1", c, ref[-1])):
        d_ = (got - want).abs().max().item()
        print(f"{name}: max diff {d_:.4f}  top1 {got.argmax().item()} vs {want.argmax().item()}  (logit 크기 {want.abs().max().item():.1f})")
    print("router 합", rec["experts"][0].sum().item(), "attn 합", rec["attn"][0].sum().item())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("model")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--prompt", action="append", default=[])
    ap.add_argument("--max-new", type=int, default=48)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    torch.set_num_threads(os.cpu_count())
    if a.check:
        return check(a.model)
    import sentencepiece as spm
    sp = spm.SentencePieceProcessor(model_file=os.path.join(a.model, "tokenizer.model"))
    br = Brain(a.model)
    res = []
    for p in a.prompt:
        t0 = time.time()
        raw = p.startswith("raw:")  # raw: 로 시작하면 대화 틀 없이 이어 쓰기
        r = trace_prompt(br, sp, p[4:] if raw else p, a.max_new, chat=not raw)
        print(f"[{time.time()-t0:.0f}s] {p!r} → {r['answer']!r}", flush=True)
        res.append(r)
        json.dump({"model": os.path.basename(os.path.abspath(a.model)), "layers": br.L, "experts": br.E, "traces": res},
                  open(a.out, "w"), ensure_ascii=False)


if __name__ == "__main__":
    main()
