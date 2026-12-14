#!/usr/bin/env python3
"""HF 모델 코드(src/model/modeling_yua.py) 검증.

1) 작은 랜덤 모델: 캐시 생성(use_cache=True) == 캐시 없는 생성 (위치 버그 잡기)
2) 진짜 가중치 앞 2층: HF YuaForCausalLM 로짓 == MaxText 재현 평가기(yua_eval_local.Layer, qmul=8) 로짓
   → export 에서 쿼리 ×8 을 가중치에 굽고 use_qk_norm=False 로 둔 게 맞는지 확인.

  python tools/test_hf_parity.py [--real /home/user/yua_local]
뮤테이션: modeling_yua.py 의 past_len 위치 계산을 되돌리면 1) 이 FAIL 해야 함.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

import torch

REPO = Path(__file__).resolve().parents[1]


def model_dir(cfg: dict) -> Path:
    d = Path(tempfile.mkdtemp(prefix="yua_hf_"))
    for f in ("configuration_yua.py", "modeling_yua.py"):
        shutil.copy(REPO / "src/model" / f, d / f)
    cfg = {"architectures": ["YuaForCausalLM"], "model_type": "yua",
           "auto_map": {"AutoConfig": "configuration_yua.YuaConfig",
                        "AutoModelForCausalLM": "modeling_yua.YuaForCausalLM"}, **cfg}
    (d / "config.json").write_text(json.dumps(cfg))
    return d


def build(cfg: dict):
    from transformers import AutoConfig, AutoModelForCausalLM
    d = model_dir(cfg)
    c = AutoConfig.from_pretrained(d, trust_remote_code=True)
    return AutoModelForCausalLM.from_config(c, trust_remote_code=True).eval()


def test_cache_positions() -> bool:
    torch.manual_seed(0)
    m = build(dict(vocab_size=97, hidden_size=64, intermediate_size=96, num_hidden_layers=2,
                   num_attention_heads=4, num_key_value_heads=2, head_dim=16, num_local_experts=4,
                   num_experts_per_tok=2, use_qk_norm=False, rope_theta=10000.0, max_position_embeddings=128))
    with torch.no_grad():
        for p in m.parameters():
            p.normal_(0, 0.3)
    ids = torch.tensor([[5, 9, 13, 2, 7, 11]])
    # 기준: 캐시 없이 매번 전체를 다시 계산
    ref = ids.clone()
    with torch.no_grad():
        for _ in range(10):
            nxt = m(input_ids=ref, use_cache=False).logits[:, -1].argmax(-1, keepdim=True)
            ref = torch.cat([ref, nxt], 1)
        # 캐시: 마스크 없이 수동 캐시 루프 (position_ids None 경로 = 고친 부분)
        out = m(input_ids=ids, use_cache=True)
        past, seq = out.past_key_values, ids
        nxt = out.logits[:, -1].argmax(-1, keepdim=True)
        for _ in range(10):
            seq = torch.cat([seq, nxt], 1)
            out = m(input_ids=nxt, past_key_values=past, use_cache=True)
            past = out.past_key_values
            nxt = out.logits[:, -1].argmax(-1, keepdim=True)
    ok = torch.equal(seq, ref[:, :seq.shape[1]])
    print(f"[1] 캐시 생성 == 전체 재계산: {'PASS' if ok else 'FAIL'}\n    ref={ref.tolist()}\n    kv ={seq.tolist()}")
    return ok


def tiny():
    torch.manual_seed(0)
    m = build(dict(vocab_size=97, hidden_size=64, intermediate_size=96, num_hidden_layers=2,
                   num_attention_heads=4, num_key_value_heads=2, head_dim=16, num_local_experts=4,
                   num_experts_per_tok=2, use_qk_norm=False, rope_theta=10000.0, max_position_embeddings=128,
                   bos_token_id=1, eos_token_id=2, pad_token_id=3))
    with torch.no_grad():
        for p in m.parameters():
            p.normal_(0, 0.3)
    return m


def test_mask_is_causal() -> bool:
    m = tiny()
    ids = torch.tensor([[5, 9, 13, 21, 7, 11]])
    with torch.no_grad():
        a = m(input_ids=ids, use_cache=False).logits
        b = m(input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False).logits
        c = m(input_ids=ids[:, :3], attention_mask=torch.ones_like(ids[:, :3]), use_cache=False).logits
    ok = torch.allclose(a, b, atol=1e-5) and torch.allclose(b[:, :3], c, atol=1e-5)
    print(f"[3] attention_mask 줘도 인과(미래 안 봄): {'PASS' if ok else 'FAIL'}")
    return ok


def test_generate() -> bool:
    m = tiny()
    ids = torch.tensor([[5, 9, 13, 21, 7, 11]])
    ref = ids.clone()
    with torch.no_grad():
        for _ in range(10):
            ref = torch.cat([ref, m(input_ids=ref, use_cache=False).logits[:, -1].argmax(-1, keepdim=True)], 1)
        kw = dict(max_new_tokens=10, do_sample=False, eos_token_id=None, pad_token_id=3, min_new_tokens=10)
        try:
            g1 = m.generate(input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=True, **kw)
            g0 = m.generate(input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False, **kw)
        except Exception as e:  # noqa: BLE001
            print(f"[4] generate(): FAIL ({type(e).__name__}: {str(e)[:200]})")
            return False
        # 왼쪽 패딩 배치: 짧은 프롬프트를 패딩해서 같이 돌려도 혼자 돌린 결과와 같아야
        short = torch.tensor([[9, 13, 21]])
        solo = m.generate(input_ids=short, attention_mask=torch.ones_like(short), use_cache=True, **kw)
        batch = torch.tensor([[3, 3, 3, 9, 13, 21], [5, 9, 13, 21, 7, 11]])
        bmask = torch.tensor([[0, 0, 0, 1, 1, 1], [1, 1, 1, 1, 1, 1]])
        gb = m.generate(input_ids=batch, attention_mask=bmask, use_cache=True, **kw)
    ok_g = torch.equal(g1, ref) and torch.equal(g0, ref)
    ok_b = torch.equal(gb[0, 3:], solo[0]) and torch.equal(gb[1], ref[0])
    print(f"[4] generate() 캐시=비캐시=수동: {'PASS' if ok_g else 'FAIL'} | 왼쪽 패딩 배치=단독: {'PASS' if ok_b else 'FAIL'}")
    if not ok_g:
        print(f"    ref={ref.tolist()}\n    g1 ={g1.tolist()}\n    g0 ={g0.tolist()}")
    if not ok_b:
        print(f"    solo={solo.tolist()}\n    batch={gb.tolist()}")
    return ok_g and ok_b


def test_real_parity(root: Path) -> bool:
    sys.path.insert(0, str(REPO / "tools"))
    import yua_eval_local as ev
    from safetensors.torch import load_file  # noqa: F401  (형식 확인용)
    n_layers = 2
    m = build(dict(vocab_size=128000, hidden_size=2048, intermediate_size=5461, num_hidden_layers=n_layers,
                   num_attention_heads=32, num_key_value_heads=8, head_dim=64, num_local_experts=8,
                   num_experts_per_tok=2, use_qk_norm=False, rope_theta=500000.0, rms_norm_eps=1e-5,
                   max_position_embeddings=2048, torch_dtype="float32"))
    sd = {}
    for f in ["embed", "head"] + [f"layer_{i:02d}" for i in range(n_layers)]:
        st = ev.ST(root / f"{f}.safetensors")
        for k in st.hdr:
            if k == "__metadata__":
                continue
            t = st.get(k)
            if k.endswith("q_proj.weight"):
                t = t * 8.0                       # export 와 같은 변환
            sd[k] = t
    missing, unexpected = m.load_state_dict(sd, strict=False)
    print(f"    missing={missing} unexpected={unexpected}")
    import sentencepiece as spm
    sp = spm.SentencePieceProcessor(model_file=str(root / "tok/yua_128k_v2.model"))
    ids = sp.Encode("한국의 수도는 서울이고, 일본의 수도는")
    with torch.no_grad():
        t = torch.tensor([ids])
        hf = m(input_ids=t, attention_mask=torch.ones_like(t), use_cache=False).logits[0]
        emb, lm, fn = ev.load_common(root)
        x = emb[torch.tensor(ids)]
        pos = torch.arange(len(ids))
        for i in range(n_layers):
            lay = ev.Layer(ev.ST(root / f"layer_{i:02d}.safetensors"), i)
            x = lay.moe(lay.attn(x, 8.0, False, pos))
        mine = ev.rms(x, fn) @ lm.T
    diff = (hf - mine).abs().max().item()
    agree = (hf.argmax(-1) == mine.argmax(-1)).float().mean().item()
    ok = diff < 1e-2 and agree == 1.0 and not missing
    print(f"[2] HF(쿼리×8 구움) vs MaxText 재현, 앞 {n_layers}층: 최대차 {diff:.2e}, argmax 일치 {agree:.0%} → {'PASS' if ok else 'FAIL'}")
    return ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", default=None)
    a = ap.parse_args()
    ok = test_cache_positions()
    ok = test_mask_is_causal() and ok
    ok = test_generate() and ok
    if a.real:
        ok = test_real_parity(Path(a.real)) and ok
    sys.exit(0 if ok else 1)
