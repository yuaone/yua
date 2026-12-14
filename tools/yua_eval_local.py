#!/usr/bin/env python3
"""HF 라이브러리 없이 MaxText 'mixtral' 디코더를 그대로 재현해 YUA MoE 를 평가 (CPU, mmap).

목적: 체크포인트가 '진짜로 학습됐는지'와 '추론 설정 중 무엇이 맞는지'를 PPL 로 판정.
  변형(variants):
    A  qmul=1  qknorm=off   — 가중치 그대로 (원래 변환기)
    B  qmul=8  qknorm=off   — MaxText 가 1/sqrt(head_dim) 를 쿼리 가중치에 녹였을 경우 (HF 로 옮길 때 ×8)
    C  qmul=1  qknorm=on    — 학습엔 없던 QK-Norm(가중치 1)을 켬 = 예전 HF config(use_qk_norm:true)
  각 변형을 BOS 있음/없음으로. 레이어 단위로 한 번씩만 읽음(디스크·RAM 절약).
  --generate 변형명 : 그 설정으로 KV 캐시 그리디 생성.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path

import numpy as np
import sentencepiece as spm
import torch
import torch.nn.functional as F

L, H, KV, HD, D, E, FFN, TOPK = 32, 32, 8, 64, 2048, 8, 5461, 2
THETA, EPS = 500000.0, 1e-5
torch.set_num_threads(4)

TEXTS = {
    "ko_news": "정부는 내년 상반기까지 전국 주요 도시의 대중교통 요금 체계를 개편하겠다고 밝혔다. "
               "이번 개편은 환승 할인 확대와 정기권 도입을 핵심으로 하며, 시민 부담을 줄이는 데 초점을 맞췄다.",
    "ko_daily": "오늘 아침에는 날씨가 꽤 쌀쌀해서 두꺼운 외투를 꺼내 입었다. 출근길 버스 안은 사람이 많았지만 "
                "창밖으로 보이는 단풍 덕분에 기분이 나쁘지 않았다.",
    "en_wiki": "The mitochondrion is a double-membrane-bound organelle found in most eukaryotic organisms. "
               "Mitochondria generate most of the cell's supply of adenosine triphosphate, used as a source of chemical energy.",
    "ja": "東京は日本の首都であり、政治・経済・文化の中心地です。多くの企業が本社を構え、世界中から観光客が訪れます。",
    "code": "def fibonacci(n):\n    if n < 2:\n        return n\n    return fibonacci(n - 1) + fibonacci(n - 2)\n",
}
VARIANTS = {"A": (1.0, False), "B": (8.0, False), "C": (1.0, True)}


# ---------------------------------------------------------------- mmap safetensors (bf16 zero-copy)
class ST:
    def __init__(self, path: Path):
        raw = open(path, "rb").read(8)
        n = int.from_bytes(raw, "little")
        self.hdr = json.loads(open(path, "rb").read(8 + n)[8:])
        self.base = 8 + n
        self.mm = np.memmap(path, dtype=np.uint8, mode="r")
        self.mmc = np.memmap(path, dtype=np.uint8, mode="c")   # copy-on-write: torch 가 쓸 수 있는 0-copy 뷰

    def get(self, name: str) -> torch.Tensor:
        m = self.hdr[name]
        a, b = m["data_offsets"]
        u16 = self.mm[self.base + a:self.base + b].view(np.uint16).reshape(m["shape"])
        return torch.from_numpy(np.array(u16)).view(torch.bfloat16).float()

    def view_bf16(self, name: str) -> torch.Tensor:
        """복사 없이 디스크(페이지 캐시) 위 bf16 텐서 — RAM 에 안 쌓임."""
        m = self.hdr[name]
        a, b = m["data_offsets"]
        u16 = self.mmc[self.base + a:self.base + b].view(np.uint16).reshape(m["shape"])
        return torch.from_numpy(u16).view(torch.bfloat16)


def rms(x, w=None):
    x = x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + EPS)
    return x * w if w is not None else x


def rope(x, pos):  # x: (T, n, HD) half-split
    inv = 1.0 / (THETA ** (torch.arange(0, HD, 2, dtype=torch.float32) / HD))
    f = pos[:, None].float() * inv[None]
    cos, sin = torch.cat([f.cos(), f.cos()], -1)[:, None], torch.cat([f.sin(), f.sin()], -1)[:, None]
    x1, x2 = x[..., :HD // 2], x[..., HD // 2:]
    return x * cos + torch.cat([-x2, x1], -1) * sin


class Layer:
    def __init__(self, st: ST, i: int):
        p = f"model.layers.{i}"
        g = st.get
        self.wq, self.wk, self.wv, self.wo = (g(f"{p}.self_attn.{n}_proj.weight") for n in "qkvo")
        self.n1, self.n2 = g(f"{p}.input_layernorm.weight"), g(f"{p}.post_attention_layernorm.weight")
        self.gate = g(f"{p}.mlp.router.gate.weight")
        self.ex = [(g(f"{p}.mlp.experts.{e}.gate_proj.weight"), g(f"{p}.mlp.experts.{e}.up_proj.weight"),
                    g(f"{p}.mlp.experts.{e}.down_proj.weight")) for e in range(E)]

    def attn(self, x, qmul, qknorm, pos, cache=None):
        T = x.shape[0]
        h = rms(x, self.n1)
        q = (h @ self.wq.T).view(T, H, HD) * qmul
        k = (h @ self.wk.T).view(T, KV, HD)
        v = (h @ self.wv.T).view(T, KV, HD)
        if qknorm:
            q, k = rms(q), rms(k)
        q, k = rope(q, pos), rope(k, pos)
        if cache is not None:
            if "k" in cache:
                k = torch.cat([cache["k"], k]); v = torch.cat([cache["v"], v])
            cache["k"], cache["v"] = k, v
        S = k.shape[0]
        k = k.repeat_interleave(H // KV, 1); v = v.repeat_interleave(H // KV, 1)
        sc = torch.einsum("thd,shd->hts", q, k) / math.sqrt(HD)
        mask = torch.ones(T, S, dtype=torch.bool).tril(S - T)
        sc = sc.masked_fill(~mask, float("-inf"))
        o = torch.einsum("hts,shd->thd", sc.softmax(-1), v).reshape(T, H * HD)
        return x + o @ self.wo.T

    def moe(self, x, stats=None):
        h = rms(x, self.n2)
        lg = h @ self.gate.T
        w, idx = lg.topk(TOPK, -1)
        w = w.softmax(-1)
        out = torch.zeros_like(h)
        for e in range(E):
            rows, slot = (idx == e).nonzero(as_tuple=True)
            if rows.numel() == 0:
                continue
            g_, u_, d_ = self.ex[e]
            y = (F.silu(h[rows] @ g_.T) * (h[rows] @ u_.T)) @ d_.T
            out.index_add_(0, rows, y * w[rows, slot, None])
            if stats is not None:
                stats[e] += rows.numel()
        return x + out


def load_common(root: Path):
    emb = ST(root / "embed.safetensors").get("model.embed_tokens.weight")
    hs = ST(root / "head.safetensors")
    return emb, hs.get("lm_head.weight"), hs.get("model.norm.weight")


def ppl(root: Path, sp, variants):
    emb, lm, fn = load_common(root)
    seqs = []
    for name, txt in TEXTS.items():
        ids = sp.Encode(txt)
        for bos in (True, False):
            seqs.append((name, bos, ([sp.bos_id()] if bos else []) + ids))
    H_ = {(v, j): emb[torch.tensor(s[2])] for v in variants for j, s in enumerate(seqs)}
    route = {v: [0] * E for v in variants}
    t0 = time.time()
    for i in range(L):
        lay = Layer(ST(root / f"layer_{i:02d}.safetensors"), i)
        for (v, j), x in H_.items():
            qmul, qkn = VARIANTS[v]
            pos = torch.arange(x.shape[0])
            x = lay.attn(x, qmul, qkn, pos)
            H_[(v, j)] = lay.moe(x, route[v] if i == L // 2 else None)
        del lay
        print(f"  layer {i} ({time.time()-t0:.0f}s)", flush=True)
    res = {}
    for (v, j), x in H_.items():
        name, bos, ids = seqs[j]
        logits = rms(x, fn) @ lm.T
        lp = logits[:-1].log_softmax(-1)
        tgt = torch.tensor(ids[1:])
        nll = -lp.gather(1, tgt[:, None]).squeeze(1)
        res.setdefault(v, {}).setdefault(bos, {})[name] = (float(nll.sum()), int(nll.numel()))
    print("\n== PPL (학습 loss 2.0 ≈ PPL 7.4) ==")
    for v in variants:
        for bos in (True, False):
            r = res[v][bos]
            tot = math.exp(sum(a for a, _ in r.values()) / sum(n for _, n in r.values()))
            per = "  ".join(f"{k}={math.exp(a / n):.1f}" for k, (a, n) in r.items())
            print(f"[{v} qmul={VARIANTS[v][0]:g} qknorm={VARIANTS[v][1]} BOS={'O' if bos else 'X'}] 전체 {tot:9.2f} | {per}")
        print(f"   라우팅(16층, 토큰수/전문가): {route[v]}")
    return res


class GenLayer(Layer):
    """생성용: 어텐션·라우터·노름은 RAM(fp32), 전문가는 디스크 mmap(bf16)에서 고른 2개만."""

    def __init__(self, st: ST, i: int):  # noqa: super 안 부름(전문가 미리 안 올림)
        p = f"model.layers.{i}"
        g = st.get
        self.wq, self.wk, self.wv, self.wo = (g(f"{p}.self_attn.{n}_proj.weight") for n in "qkvo")
        self.n1, self.n2 = g(f"{p}.input_layernorm.weight"), g(f"{p}.post_attention_layernorm.weight")
        self.gate = g(f"{p}.mlp.router.gate.weight")
        self.st, self.p = st, p

    def expert(self, e):
        return tuple(self.st.view_bf16(f"{self.p}.mlp.experts.{e}.{n}.weight")
                     for n in ("gate_proj", "up_proj", "down_proj"))

    def moe(self, x, stats=None):
        h = rms(x, self.n2)
        w, idx = (h @ self.gate.T).topk(TOPK, -1)
        w = w.softmax(-1)
        out = torch.zeros_like(h)
        for e in idx.unique().tolist():
            rows, slot = (idx == e).nonzero(as_tuple=True)
            g_, u_, d_ = (t.float() for t in self.expert(e))   # 고른 전문가만 fp32 (CPU bf16 행렬곱은 느림)
            y = F.linear(F.silu(F.linear(h[rows], g_)) * F.linear(h[rows], u_), d_)
            out.index_add_(0, rows, y * w[rows, slot, None])
        return x + out


def generate(root: Path, sp, v: str, prompts, n_new: int, bos: bool, temp: float):
    qmul, qkn = VARIANTS[v]
    emb, lm, fn = load_common(root)
    layers = [GenLayer(ST(root / f"layer_{i:02d}.safetensors"), i) for i in range(L)]
    g = torch.Generator().manual_seed(0)
    for pr in prompts:
        ids = ([sp.bos_id()] if bos else []) + sp.Encode(pr)
        caches = [{} for _ in range(L)]
        x = emb[torch.tensor(ids)]; pos = torch.arange(len(ids)); out = []
        t0 = time.time()
        for step in range(n_new):
            h = x
            for i, lay in enumerate(layers):
                h = lay.moe(lay.attn(h, qmul, qkn, pos, caches[i]))
            lg = (rms(h[-1:], fn) @ lm.T)[0]
            if out:  # 같은 말 반복 살짝 억제 (repetition penalty 1.15)
                for t in set(out[-32:]):
                    lg[t] = lg[t] / 1.15 if lg[t] > 0 else lg[t] * 1.15
            nxt = int(lg.argmax()) if temp <= 0 else int(torch.multinomial((lg / temp).softmax(-1), 1, generator=g))
            if nxt == sp.eos_id():
                break
            out.append(nxt)
            if step == 0:
                print(f"   (첫 토큰 {time.time()-t0:.1f}s)", flush=True)
            x = emb[torch.tensor([nxt])]; pos = torch.tensor([len(ids) + step])
        print(f"[{v} bos={'O' if bos else 'X'} t={temp}] {pr!r} → {sp.Decode(out)!r}  ({time.time()-t0:.0f}s)", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/home/user/yua_local")
    ap.add_argument("--tok", default="/home/user/yua_local/tok/yua_128k_v2.model")
    ap.add_argument("--variants", default="ABC")
    ap.add_argument("--generate", default=None)
    ap.add_argument("--n-new", type=int, default=24)
    ap.add_argument("--bos", action="store_true")
    ap.add_argument("--temp", type=float, default=0.0)
    ap.add_argument("--prompts", default="한국의 수도는|인공지능의 미래는|The capital of France is|def is_prime(n):")
    a = ap.parse_args()
    sp = spm.SentencePieceProcessor(model_file=a.tok)
    root = Path(a.root)
    if a.generate:
        generate(root, sp, a.generate, a.prompts.split("|"), a.n_new, a.bos, a.temp)
    else:
        ppl(root, sp, list(a.variants))


if __name__ == "__main__":
    main()
