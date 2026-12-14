#!/usr/bin/env python3
"""YUA MoE 체크포인트 구출 + 올바른 HF 변환 (Cloud Shell용, 빌링·TPU·토치 불필요).

왜 새로 짰나 (2026-12-14 진단):
  1. 기존 convert_maxtext_moe_to_hf.py 는 QK-Norm(query_norm/key_norm) 가중치를 변환에서 빠뜨림
     → 학습은 QK-Norm 켜고, 추론은 초기값/없음 → 글자 깨짐.
  2. vocab 128000(학습) vs 128008(HF config) 불일치.
  3. 체크포인트(97GB, OCDBT)를 통째로 못 내려받는 환경(Cloud Shell 5GB) → 텐서 조각씩 원격으로 읽어
     bf16 safetensors 조각(≈1GB)으로 만들고, 조각마다 허깅페이스에 올린 뒤 지움.

사용 (Cloud Shell):
  pip install -q --user tensorstore numpy huggingface_hub
  # 1단계: 키·모양만 보기 (접근 확인 + QK-Norm 키 확인)
  python3 rescue_moe_ckpt.py --ckpt gs://yua-data-v1/maxtext_moe/yua_moe_real/checkpoints/27500/items --list
  # 2단계: 변환 + 업로드 (huggingface-cli login 먼저)
  python3 rescue_moe_ckpt.py --ckpt gs://.../27500/items --convert --repo jungwon-ai/YUA-MoE-9.45B-step27500

HF 키 이름은 src/model/modeling_yua.py(YuaForCausalLM) 기준:
  model.embed_tokens.weight · model.layers.{i}.self_attn.{q,k,v,o}_proj.weight · self_attn.{q,k}_norm.weight
  model.layers.{i}.input_layernorm.weight · post_attention_layernorm.weight
  model.layers.{i}.mlp.router.gate.weight · mlp.experts.{e}.{gate_proj,up_proj,down_proj}.weight
  model.norm.weight · lm_head.weight
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

try:
    import tensorstore as ts
except ImportError:
    sys.exit("pip install --user tensorstore 먼저")

# ---------------------------------------------------------------- 설정
ARCH = dict(d_model=2048, n_layers=32, n_heads=32, n_kv_heads=8, head_dim=64,
            ffn_dim=5461, num_experts=8, top_k=2, rope_theta=500000.0, rms_norm_eps=1e-5,
            max_position_embeddings=2048)

# MaxText 파라미터 이름 끝부분 → 우리가 부르는 이름. (옵티마이저 상태는 'opt_state' 들어가서 자동 제외)
WANT = {
    "embed":     "token_embedder.embedding",
    "q":         "self_attention.query.kernel",
    "k":         "self_attention.key.kernel",
    "v":         "self_attention.value.kernel",
    "o":         "self_attention.out.kernel",
    "q_norm":    "self_attention.query_norm.scale",
    "k_norm":    "self_attention.key_norm.scale",
    "gate":      "MoeBlock_0.gate.kernel",
    "wi_0":      "MoeBlock_0.wi_0",
    "wi_1":      "MoeBlock_0.wi_1",
    "wo":        "MoeBlock_0.wo",
    "pre_norm":  "pre_self_attention_layer_norm.scale",
    "post_norm": "post_self_attention_layer_norm.scale",
    "final_norm": "decoder_norm.scale",
    "lm_head":   "logits_dense.kernel",
}
TOKENIZERS = {"v2": "gs://yua-data-v1/tokenizer/yua_128k_v2.model",
              "v3": "gs://yua-data-v1/tokenizer/yua_128k_v3.model"}
RAW_GH = "https://raw.githubusercontent.com/yuaone/yua/main/src/model/"


# ---------------------------------------------------------------- GCS/OCDBT 읽기
def kv_base(ckpt: str) -> dict:
    m = re.match(r"gs://([^/]+)/(.*)", ckpt)
    if not m:
        return {"driver": "file", "path": ckpt.rstrip("/") + "/"}
    bucket, path = m.group(1), m.group(2).rstrip("/") + "/"
    return {"driver": "gcs", "bucket": bucket, "path": path}


def discover(ckpt: str) -> dict[str, dict]:
    """OCDBT 안의 배열 이름 → {shape, dtype, driver}. 옵티마이저 포함 전부."""
    kv = ts.KvStore.open({"driver": "ocdbt", "base": kv_base(ckpt)}).result()
    keys = [k.decode() if isinstance(k, bytes) else k for k in kv.list().result()]
    names: dict[str, str] = {}
    for k in keys:
        if k.endswith("/zarr.json"):
            names[k[: -len("/zarr.json")]] = "zarr3"
        elif k.endswith("/.zarray"):
            names[k[: -len("/.zarray")]] = "zarr"
    out = {}
    for name, drv in sorted(names.items()):
        try:
            arr = open_array(ckpt, name, drv)
            out[name] = {"shape": list(arr.shape), "dtype": str(arr.dtype.name), "driver": drv}
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": str(e)[:120], "driver": drv}
    return out


def open_array(ckpt: str, name: str, driver: str):
    spec = {"driver": driver, "kvstore": {"driver": "ocdbt", "base": kv_base(ckpt), "path": name + "/"}}
    return ts.open(spec, open=True, read=True).result()


def resolve(names: dict[str, dict]) -> dict[str, str]:
    """WANT 의 끝부분으로 실제 파라미터 이름 찾기 (옵티마이저 제외)."""
    found = {}
    for short, suffix in WANT.items():
        cands = [n for n in names if "opt_state" not in n and n.replace("/", ".").endswith(suffix)]
        if len(cands) == 1:
            found[short] = cands[0]
        elif len(cands) > 1:
            # params.params... 처럼 가장 짧은 것 우선
            found[short] = sorted(cands, key=len)[0]
    return found


# ---------------------------------------------------------------- bf16 / safetensors
def to_bf16_bits(a: np.ndarray) -> np.ndarray:
    """float32/bfloat16 → bf16 비트(uint16), round-to-nearest-even."""
    if a.dtype.name == "bfloat16":
        return np.ascontiguousarray(a).view(np.uint16)
    a = np.ascontiguousarray(a, dtype=np.float32)
    b = a.view(np.uint32)
    lsb = (b >> 16) & 1
    b = (b + 0x7FFF + lsb) >> 16
    return b.astype(np.uint16)


def write_safetensors(path: Path, tensors: dict[str, np.ndarray]) -> int:
    """tensors: 이름 → uint16(bf16 비트) 배열. 반환: 바이트 수."""
    header, offset = {"__metadata__": {"format": "pt"}}, 0
    for name, t in tensors.items():
        n = t.nbytes
        header[name] = {"dtype": "BF16", "shape": list(t.shape), "data_offsets": [offset, offset + n]}
        offset += n
    h = json.dumps(header, separators=(",", ":")).encode()
    h += b" " * (-len(h) % 8)
    with open(path, "wb") as f:
        f.write(len(h).to_bytes(8, "little"))
        f.write(h)
        for t in tensors.values():
            f.write(np.ascontiguousarray(t).tobytes())
    return offset


# ---------------------------------------------------------------- 변환
class Converter:
    def __init__(self, ckpt: str, names: dict, found: dict, out: Path, repo: str | None,
                 layers_per_shard: int, max_layers: int | None):
        self.ckpt, self.names, self.found, self.out = ckpt, names, found, out
        self.repo, self.lps = repo, layers_per_shard
        self.L = min(ARCH["n_layers"], max_layers) if max_layers else ARCH["n_layers"]
        self.weight_map: dict[str, str] = {}
        self.total = 0
        self.api = None
        self.existing: set[str] = set()
        if repo:
            from huggingface_hub import HfApi
            self.api = HfApi()
            self.api.create_repo(repo, repo_type="model", exist_ok=True)
            self.existing = set(self.api.list_repo_files(repo))
        out.mkdir(parents=True, exist_ok=True)
        self._cache = {}

    def arr(self, short: str):
        name = self.found[short]
        if name not in self._cache:
            self._cache[name] = open_array(self.ckpt, name, self.names[name]["driver"])
        return self._cache[name]

    def read(self, short: str, index=()) -> np.ndarray:
        return np.asarray(self.arr(short)[index].read().result())

    def layer_axis(self, short: str) -> int:
        shape = self.names[self.found[short]]["shape"]
        ax = [i for i, s in enumerate(shape) if s == ARCH["n_layers"]]
        if not ax:
            raise RuntimeError(f"{short}: 레이어 축(=32) 못 찾음 shape={shape}")
        return ax[0]

    def rows_bf16(self, short: str, chunk: int = 16384) -> np.ndarray:
        """큰 2D(embed/lm_head)를 행 단위로 읽어 bf16 으로 (RAM 절약)."""
        a = self.arr(short)
        out = np.empty(a.shape, dtype=np.uint16)
        for s in range(0, a.shape[0], chunk):
            out[s:s + chunk] = to_bf16_bits(np.asarray(a[s:s + chunk].read().result()))
        return out

    # ---- 조각 만들기
    def shard_embed(self):
        return {"model.embed_tokens.weight": self.rows_bf16("embed")}

    def shard_head(self):
        lm = self.rows_bf16("lm_head")                       # (d, V) → T → (V, d)
        return {"lm_head.weight": np.ascontiguousarray(lm.T),
                "model.norm.weight": to_bf16_bits(self.read("final_norm"))}

    def shard_layers(self, lo: int, hi: int) -> dict[str, np.ndarray]:
        d, H, KV, HD, E = (ARCH[k] for k in ("d_model", "n_heads", "n_kv_heads", "head_dim", "num_experts"))
        t: dict[str, np.ndarray] = {}
        for i in range(lo, hi):
            p = f"model.layers.{i}"
            sl = lambda short: tuple(i if ax == self.layer_axis(short) else slice(None)  # noqa: E731
                                     for ax in range(len(self.names[self.found[short]]["shape"])))
            q = self.read("q", sl("q")).reshape(d, H * HD).T
            k = self.read("k", sl("k")).reshape(d, KV * HD).T
            v = self.read("v", sl("v")).reshape(d, KV * HD).T
            o = self.read("o", sl("o")).reshape(H * HD, d).T
            t[f"{p}.self_attn.q_proj.weight"] = to_bf16_bits(q)
            t[f"{p}.self_attn.k_proj.weight"] = to_bf16_bits(k)
            t[f"{p}.self_attn.v_proj.weight"] = to_bf16_bits(v)
            t[f"{p}.self_attn.o_proj.weight"] = to_bf16_bits(o)
            if "q_norm" in self.found:
                qn, kn = self.read("q_norm", sl("q_norm")), self.read("k_norm", sl("k_norm"))
                assert qn.shape == (HD,) and kn.shape == (HD,), (qn.shape, kn.shape)
                t[f"{p}.self_attn.q_norm.weight"] = to_bf16_bits(qn)
                t[f"{p}.self_attn.k_norm.weight"] = to_bf16_bits(kn)
            gate = self.read("gate", sl("gate"))                 # (d, E)
            t[f"{p}.mlp.router.gate.weight"] = to_bf16_bits(gate.T)
            # 전문가: (E, L, d, FFN) / wo (E, L, FFN, d) — 전문가 축 0 가정, 레이어 축은 탐지
            for e in range(E):
                def esl(short):
                    shape = self.names[self.found[short]]["shape"]
                    la = self.layer_axis(short)
                    return tuple(e if ax == 0 else (i if ax == la else slice(None)) for ax in range(len(shape)))
                w1 = self.read("wi_0", esl("wi_0"))              # (d, FFN)
                w3 = self.read("wi_1", esl("wi_1"))
                w2 = self.read("wo", esl("wo"))                  # (FFN, d)
                ep = f"{p}.mlp.experts.{e}"
                t[f"{ep}.gate_proj.weight"] = to_bf16_bits(w1.T)
                t[f"{ep}.up_proj.weight"] = to_bf16_bits(w3.T)
                t[f"{ep}.down_proj.weight"] = to_bf16_bits(w2.T)
            t[f"{p}.input_layernorm.weight"] = to_bf16_bits(self.read("pre_norm", sl("pre_norm")))
            t[f"{p}.post_attention_layernorm.weight"] = to_bf16_bits(self.read("post_norm", sl("post_norm")))
            print(f"    layer {i} ok", flush=True)
        return t

    # ---- 저장 + 업로드
    def emit(self, fname: str, tensors: dict[str, np.ndarray]):
        for n, t in tensors.items():
            self.weight_map[n] = fname
            self.total += t.nbytes
        if fname in self.existing:
            print(f"  ↩ {fname} 이미 HF에 있음 — 건너뜀 (재개)")
            return
        path = self.out / fname
        write_safetensors(path, tensors)
        print(f"  💾 {fname} {path.stat().st_size / 1e9:.2f} GB", flush=True)
        if self.api:
            for attempt in range(5):
                try:
                    self.api.upload_file(path_or_fileobj=str(path), path_in_repo=fname,
                                         repo_id=self.repo, repo_type="model")
                    print(f"  ☁️ 업로드 완료 {fname}", flush=True)
                    path.unlink()
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"  ⚠️ 업로드 실패({attempt + 1}/5): {e}"); time.sleep(10 * (attempt + 1))
            else:
                raise RuntimeError(f"업로드 5번 실패: {fname}")

    def run(self, tokenizer: str):
        shards = [("model-embed.safetensors", self.shard_embed)]
        for lo in range(0, self.L, self.lps):
            hi = min(lo + self.lps, self.L)
            shards.append((f"model-layers-{lo:02d}-{hi - 1:02d}.safetensors",
                           (lambda lo=lo, hi=hi: self.shard_layers(lo, hi))))
        shards.append(("model-head.safetensors", self.shard_head))
        for fname, fn in shards:
            print(f"\n== {fname}", flush=True)
            self.emit(fname, fn())
        self.finish(tokenizer)

    def finish(self, tokenizer: str):
        vocab = self.names[self.found["embed"]]["shape"][0]
        cfg = {
            "architectures": ["YuaForCausalLM"], "model_type": "yua",
            "auto_map": {"AutoConfig": "configuration_yua.YuaConfig",
                         "AutoModelForCausalLM": "modeling_yua.YuaForCausalLM"},
            "vocab_size": vocab, "hidden_size": ARCH["d_model"], "intermediate_size": ARCH["ffn_dim"],
            "num_hidden_layers": self.L, "num_attention_heads": ARCH["n_heads"],
            "num_key_value_heads": ARCH["n_kv_heads"], "head_dim": ARCH["head_dim"],
            "max_position_embeddings": ARCH["max_position_embeddings"], "rope_theta": ARCH["rope_theta"],
            "rms_norm_eps": ARCH["rms_norm_eps"], "hidden_act": "silu", "tie_word_embeddings": False,
            "use_qk_norm": "q_norm" in self.found, "num_dense_layers": 0,
            "num_experts_per_tok": ARCH["top_k"], "num_local_experts": ARCH["num_experts"],
            "num_shared_experts": 0, "router_type": "topk", "router_aux_loss_coef": 0.01,
            "mtp_enabled": False, "torch_dtype": "bfloat16",
            "bos_token_id": 2, "eos_token_id": 3, "pad_token_id": 0,
        }
        files = {"config.json": json.dumps(cfg, indent=2),
                 "model.safetensors.index.json": json.dumps(
                     {"metadata": {"total_size": self.total}, "weight_map": self.weight_map}, indent=1),
                 "conversion_report.json": json.dumps(
                     {"ckpt": self.ckpt, "found": self.found, "qk_norm": "q_norm" in self.found,
                      "vocab": vocab, "layers": self.L, "tensors": len(self.weight_map),
                      "shapes": {k: self.names[v] for k, v in self.found.items()}}, indent=1)}
        # 모델 코드 (GitHub 원본) — vocab 기본값 128008 → 실제 값으로 고쳐서
        import urllib.request
        for py in ("configuration_yua.py", "modeling_yua.py"):
            src = urllib.request.urlopen(RAW_GH + py, timeout=60).read().decode()
            if py == "configuration_yua.py":
                src = src.replace("vocab_size: int = 128008", f"vocab_size: int = {vocab}")
            files[py] = src
        for name, body in files.items():
            (self.out / name).write_text(body, encoding="utf-8")
        # 토크나이저 2개 다 올리고, 선택한 걸 tokenizer.model 로
        for ver, gs in TOKENIZERS.items():
            dst = self.out / f"tokenizer_{ver}.model"
            subprocess.run(["gsutil", "-q", "cp", gs, str(dst)], check=False)
        chosen = self.out / f"tokenizer_{tokenizer}.model"
        if chosen.exists():
            shutil.copy(chosen, self.out / "tokenizer.model")
        if self.api:
            self.api.upload_folder(folder_path=str(self.out), repo_id=self.repo, repo_type="model",
                                   ignore_patterns=["*.safetensors"])
            print(f"\n✅ 전부 올림: https://huggingface.co/{self.repo}")
        print(json.dumps(json.loads(files["conversion_report.json"]), indent=1, ensure_ascii=False))


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ckpt", required=True)
    p.add_argument("--list", action="store_true")
    p.add_argument("--convert", action="store_true")
    p.add_argument("--repo", default=None, help="HF repo (없으면 로컬에만)")
    p.add_argument("--out", default="/tmp/yua_hf")
    p.add_argument("--tokenizer", default="v2", choices=["v2", "v3"])
    p.add_argument("--layers-per-shard", type=int, default=2)
    p.add_argument("--max-layers", type=int, default=None, help="시험용: 앞 N층만")
    p.add_argument("--allow-missing-qknorm", action="store_true")
    a = p.parse_args()

    print(f"체크포인트: {a.ckpt}\n배열 목록 읽는 중…", flush=True)
    names = discover(a.ckpt)
    found = resolve(names)
    params = {n: m for n, m in names.items() if "opt_state" not in n}
    print(f"배열 {len(names)}개 (params {len(params)}개)\n")
    if a.list or not a.convert:
        for n, m in params.items():
            print(f"  {n}  {m.get('shape')}  {m.get('dtype')}")
        print("\n== 매핑 결과 ==")
        for short, suffix in WANT.items():
            print(f"  {short:11s} → {found.get(short, '❌ 없음')}  {names.get(found.get(short, ''), {}).get('shape', '')}")
        missing = [s for s in WANT if s not in found]
        print("\n빠진 것:", missing or "없음 ✅")
        if "q_norm" not in found:
            print("⚠️ QK-Norm 키 없음 — 이름 패턴 다를 수 있음. 위 목록에서 'norm' 들어간 줄을 보내줘.")
        return
    missing = [s for s in WANT if s not in found and s not in ("q_norm", "k_norm")]
    if missing:
        sys.exit(f"필수 파라미터 없음: {missing}")
    if "q_norm" not in found and not a.allow_missing_qknorm:
        sys.exit("QK-Norm 키 없음 — 학습은 qk_norm=true 였음. 이름 확인 후 WANT 수정 또는 --allow-missing-qknorm")
    Converter(a.ckpt, names, found, Path(a.out), a.repo, a.layers_per_shard, a.max_layers).run(a.tokenizer)


if __name__ == "__main__":
    main()
