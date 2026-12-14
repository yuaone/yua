#!/usr/bin/env python3
"""MaxText(OCDBT/zarr3) MoE 체크포인트 → 로컬 HF(YuaForCausalLM) 이름의 bf16 safetensors.

체크포인트 조각(chunk) 구조: 큰 배열은 d_model 을 128씩 16조각으로 자르고, 조각마다 32층·8전문가가 다 들어 있음.
→ '한 층만' 읽으면 배열 전체를 받게 됨. 그래서 조각을 한 번씩만 읽어 bf16 memmap 에 모은 뒤 로컬에서 층별로 쪼갠다.
q 커널은 학습 그대로(스케일 손대지 않음). 스케일·QK-Norm 은 eval 로 판정 후 export 단계에서.

  GOOGLE_APPLICATION_CREDENTIALS=sa.json python dl_maxtext_local.py --out /home/user/yua_local --tmp /home/user/yua_tmp
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import tensorstore as ts

BASE = {"driver": "gcs", "bucket": "yua-data-v1",
        "path": "maxtext_moe/yua_moe_real/checkpoints/27500/items/"}
P = "params.params."
L, H, KV, HD, D, E, FFN, V = 32, 32, 8, 64, 2048, 8, 5461, 128000
ARR = {  # 이름: (체크포인트 경로, 전체 모양, 128로 잘린 축)
    "q": ("decoder.layers.self_attention.query.kernel", (D, L, H, HD), 0),
    "k": ("decoder.layers.self_attention.key.kernel", (D, L, KV, HD), 0),
    "v": ("decoder.layers.self_attention.value.kernel", (D, L, KV, HD), 0),
    "o": ("decoder.layers.self_attention.out.kernel", (H, L, HD, D), 3),
    "gate": ("decoder.layers.MoeBlock_0.gate.kernel", (D, L, E), 0),
    "pre": ("decoder.layers.pre_self_attention_layer_norm.scale", (D, L), 0),
    "post": ("decoder.layers.post_self_attention_layer_norm.scale", (D, L), 0),
    "wi_0": ("decoder.layers.MoeBlock_0.wi_0", (E, L, D, FFN), 2),
    "wi_1": ("decoder.layers.MoeBlock_0.wi_1", (E, L, D, FFN), 2),
    "wo": ("decoder.layers.MoeBlock_0.wo", (E, L, FFN, D), 3),
}
CH = 128


def bf16_bits(a: np.ndarray) -> np.ndarray:
    b = np.ascontiguousarray(a, dtype=np.float32).view(np.uint32)
    return ((b + 0x7FFF + ((b >> 16) & 1)) >> 16).astype(np.uint16)


def write_st(path: Path, tensors: dict[str, np.ndarray]):
    hdr, off = {"__metadata__": {"format": "pt"}}, 0
    for n, t in tensors.items():
        hdr[n] = {"dtype": "BF16", "shape": list(t.shape), "data_offsets": [off, off + t.nbytes]}
        off += t.nbytes
    h = json.dumps(hdr, separators=(",", ":")).encode(); h += b" " * (-len(h) % 8)
    tmp = path.with_suffix(".part")
    with open(tmp, "wb") as f:
        f.write(len(h).to_bytes(8, "little")); f.write(h)
        for t in tensors.values():
            f.write(np.ascontiguousarray(t).tobytes())
    tmp.rename(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/home/user/yua_local")
    ap.add_argument("--tmp", default="/home/user/yua_tmp")
    a = ap.parse_args()
    out, tmp = Path(a.out), Path(a.tmp)
    out.mkdir(parents=True, exist_ok=True); tmp.mkdir(parents=True, exist_ok=True)
    ctx = ts.Context({"gcs_request_concurrency": {"limit": 32}, "cache_pool": {"total_bytes_limit": 0}})

    def op(n):
        return ts.open({"driver": "zarr3", "kvstore": {"driver": "ocdbt", "base": BASE, "path": P + n + "/"}},
                       open=True, read=True, context=ctx).result()

    t0 = time.time()
    mm = {}
    for name, (path, shape, ax) in ARR.items():
        f = tmp / f"{name}.u16"; done = tmp / f"{name}.done"
        mm[name] = np.memmap(f, dtype=np.uint16, mode="r+" if f.exists() else "w+", shape=shape)
        if done.exists():
            print(f"{name}: 이미 받음", flush=True); continue
        arr = op(path)
        assert tuple(arr.shape) == shape, (name, arr.shape, shape)
        for c in range(shape[ax] // CH):
            idx = [slice(None)] * len(shape); idx[ax] = slice(c * CH, (c + 1) * CH)
            chunk = np.asarray(arr[tuple(idx)].read().result())
            mm[name][tuple(idx)] = bf16_bits(chunk); del chunk
        mm[name].flush(); done.touch()
        print(f"{name} {shape} 받음  {time.time()-t0:.0f}s", flush=True)

    for i in range(L):
        fp = out / f"layer_{i:02d}.safetensors"
        if fp.exists():
            continue
        p = f"model.layers.{i}"
        t = {
            f"{p}.self_attn.q_proj.weight": mm["q"][:, i].reshape(D, H * HD).T,
            f"{p}.self_attn.k_proj.weight": mm["k"][:, i].reshape(D, KV * HD).T,
            f"{p}.self_attn.v_proj.weight": mm["v"][:, i].reshape(D, KV * HD).T,
            f"{p}.self_attn.o_proj.weight": mm["o"][:, i].reshape(H * HD, D).T,
            f"{p}.mlp.router.gate.weight": mm["gate"][:, i].T,
            f"{p}.input_layernorm.weight": mm["pre"][:, i],
            f"{p}.post_attention_layernorm.weight": mm["post"][:, i],
        }
        for e in range(E):
            ep = f"{p}.mlp.experts.{e}"
            t[f"{ep}.gate_proj.weight"] = mm["wi_0"][e, i].T
            t[f"{ep}.up_proj.weight"] = mm["wi_1"][e, i].T
            t[f"{ep}.down_proj.weight"] = mm["wo"][e, i].T
        write_st(fp, t)
        print(f"layer {i} 저장  {time.time()-t0:.0f}s", flush=True)
    print(f"DONE {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
