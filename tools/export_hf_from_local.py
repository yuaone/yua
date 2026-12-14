#!/usr/bin/env python3
"""로컬 원본(dl_maxtext_local.py 결과) → 허깅페이스 업로드용 폴더.

바꾸는 것 (근거: tools/yua_eval_local.py PPL — A 161~206 / B 11.6 / C 43~55):
  - q_proj.weight ×8 (=√head_dim). MaxText 는 1/√d 를 쿼리 가중치에 녹여 학습(실행 땐 안 나눔).
    HF(SDPA)는 실행 때 1/√d 로 나누므로 ×8 을 구워 넣어야 같아짐. bf16 에서 ×8 은 지수만 바뀌어 손실 0.
  - use_qk_norm=False (체크포인트에 query_norm/key_norm 없음 — MaxText mixtral 블록이 옵션을 무시)
  - vocab 128000 (토크나이저 v2·임베딩 모양), bos=1 eos=2 pad=3, BOS 안 붙임(학습 데이터에 없음: BOS=X 가 PPL 낮음)
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
L = 32


def read_st(path: Path):
    with open(path, "rb") as f:
        n = int.from_bytes(f.read(8), "little")
        hdr = json.loads(f.read(n))
    mm = np.memmap(path, dtype=np.uint8, mode="r")
    return hdr, mm, 8 + n


def times8_bf16(u16: np.ndarray) -> np.ndarray:
    f = (u16.astype(np.uint32) << 16).view(np.float32) * np.float32(8.0)
    b = f.view(np.uint32)
    return ((b + 0x7FFF + ((b >> 16) & 1)) >> 16).astype(np.uint16)


def write_st(path: Path, items: list[tuple[str, list, bytes]]):
    hdr, off = {"__metadata__": {"format": "pt"}}, 0
    for name, shape, data in items:
        hdr[name] = {"dtype": "BF16", "shape": shape, "data_offsets": [off, off + len(data)]}
        off += len(data)
    h = json.dumps(hdr, separators=(",", ":")).encode(); h += b" " * (-len(h) % 8)
    with open(path, "wb") as f:
        f.write(len(h).to_bytes(8, "little")); f.write(h)
        for _, _, data in items:
            f.write(data)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="/home/user/yua_local")
    ap.add_argument("--out", default="/home/user/yua_hf")
    a = ap.parse_args()
    src, out = Path(a.src), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    weight_map, total = {}, 0
    files = [("embed", "model-embed.safetensors")] + \
            [(f"layer_{i:02d}", f"model-layer-{i:02d}.safetensors") for i in range(L)] + \
            [("head", "model-head.safetensors")]
    for s, d in files:
        hdr, mm, base = read_st(src / f"{s}.safetensors")
        items = []
        for name, m in hdr.items():
            if name == "__metadata__":
                continue
            a_, b_ = m["data_offsets"]
            raw = mm[base + a_:base + b_]
            if name.endswith("self_attn.q_proj.weight"):
                raw = times8_bf16(raw.view(np.uint16)).view(np.uint8)
            items.append((name, m["shape"], bytes(raw)))
            weight_map[name] = d
            total += b_ - a_
        if not (out / d).exists():
            write_st(out / d, items)
        print(f"{d} ({len(items)} tensors)", flush=True)

    (out / "model.safetensors.index.json").write_text(json.dumps(
        {"metadata": {"total_size": total}, "weight_map": weight_map}, indent=1))
    cfg = {
        "architectures": ["YuaForCausalLM"], "model_type": "yua",
        "auto_map": {"AutoConfig": "configuration_yua.YuaConfig",
                     "AutoModelForCausalLM": "modeling_yua.YuaForCausalLM"},
        "vocab_size": 128000, "hidden_size": 2048, "intermediate_size": 5461, "num_hidden_layers": 32,
        "num_attention_heads": 32, "num_key_value_heads": 8, "head_dim": 64,
        "max_position_embeddings": 2048, "rope_theta": 500000.0, "rms_norm_eps": 1e-05, "hidden_act": "silu",
        "tie_word_embeddings": False, "use_qk_norm": False, "num_dense_layers": 0,
        "num_experts_per_tok": 2, "num_local_experts": 8, "num_shared_experts": 0, "router_type": "topk",
        "router_aux_loss_coef": 0.01, "mtp_enabled": False, "use_cache": True,
        "bos_token_id": 1, "eos_token_id": 2, "pad_token_id": 3, "torch_dtype": "bfloat16",
    }
    (out / "config.json").write_text(json.dumps(cfg, indent=2))
    (out / "generation_config.json").write_text(json.dumps(
        {"bos_token_id": 1, "eos_token_id": 2, "pad_token_id": 3, "do_sample": True, "temperature": 0.7,
         "top_p": 0.9, "repetition_penalty": 1.15, "max_new_tokens": 256}, indent=2))
    for f in ("configuration_yua.py", "modeling_yua.py"):
        shutil.copy(REPO / "src/model" / f, out / f)
    shutil.copy(src / "tok/yua_128k_v2.model", out / "tokenizer.model")
    (out / "tokenizer_config.json").write_text(json.dumps({
        "tokenizer_class": "LlamaTokenizer", "legacy": False, "add_bos_token": False, "add_eos_token": False,
        "bos_token": "<s>", "eos_token": "</s>", "unk_token": "<unk>", "pad_token": "<pad>",
        "clean_up_tokenization_spaces": False, "model_max_length": 2048,
        "sp_model_kwargs": {}}, indent=2))
    (out / "special_tokens_map.json").write_text(json.dumps(
        {"bos_token": "<s>", "eos_token": "</s>", "unk_token": "<unk>", "pad_token": "<pad>"}, indent=2))
    shutil.copy(REPO / "tools/yua_eval_local.py", out / "yua_eval_local.py")
    print(f"DONE total {total/1e9:.2f} GB", flush=True)


if __name__ == "__main__":
    main()
