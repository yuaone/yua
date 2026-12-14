"""YUA(HF, q×8 반영본) → Mixtral 표준 형식.

YUA 는 MaxText 'mixtral' 틀로 학습됨: RMSNorm · GQA · RoPE(반쪽 나눔) · 전문가 8명 중 2명(top-k 뒤 다시 정규화)
· SwiGLU 전문가. Mixtral 과 구조가 같아서 가중치 이름만 바꾸면 transformers·vLLM·llama.cpp 가 그대로 읽는다.

  mlp.router.gate          → block_sparse_moe.gate
  mlp.experts.E.gate_proj  → block_sparse_moe.experts.E.w1
  mlp.experts.E.down_proj  → block_sparse_moe.experts.E.w2
  mlp.experts.E.up_proj    → block_sparse_moe.experts.E.w3

  python tools/export_mixtral.py SRC_YUA_HF OUT [--move] [--keep 이름,...]
    --move : 변환한 원본 조각을 바로 지움 (디스크 아끼기, 원본은 HF 에 있음)
"""
import argparse
import json
import re
import shutil
from pathlib import Path

from safetensors import safe_open
from safetensors.torch import save_file

_MAP = [
    (re.compile(r"\.mlp\.router\.gate\.weight$"), ".block_sparse_moe.gate.weight"),
    (re.compile(r"\.mlp\.experts\.(\d+)\.gate_proj\.weight$"), r".block_sparse_moe.experts.\1.w1.weight"),
    (re.compile(r"\.mlp\.experts\.(\d+)\.down_proj\.weight$"), r".block_sparse_moe.experts.\1.w2.weight"),
    (re.compile(r"\.mlp\.experts\.(\d+)\.up_proj\.weight$"), r".block_sparse_moe.experts.\1.w3.weight"),
]

# 역할 뒤 구분은 줄바꿈 대신 띄어쓰기: YUA 토크나이저(nmt_nfkc)는 줄바꿈을 띄어쓰기로 바꾸므로 원본·HF 에선
# 두 틀이 완전히 같은 토큰이고, llama.cpp(정규화 없음)에선 줄바꿈이 YUA 가 못 본 <0x0A> 가 되기 때문.
CHAT_TEMPLATE = (
    "{% for message in messages %}"
    "{{ '<|im_start|>' + message['role'] + ' ' + message['content'] + '<|im_end|>' }}"
    "{% endfor %}"
    "{% if add_generation_prompt %}{{ '<|im_start|>assistant ' }}{% endif %}"
)


def rename(k: str) -> str:
    for pat, rep in _MAP:
        if pat.search(k):
            return pat.sub(rep, k)
    if ".mlp." in k:
        raise ValueError(f"모르는 MLP 가중치: {k}")
    return k


def mixtral_config(src: dict) -> dict:
    if src.get("num_shared_experts", 0) or src.get("num_dense_layers", 0) or src.get("use_qk_norm"):
        raise ValueError("공유 전문가·dense 층·QK-Norm 이 있으면 Mixtral 과 다름 — 변환 불가")
    if src.get("router_type", "topk") != "topk":
        raise ValueError("router_type topk 만 Mixtral 과 같음")
    hd = src.get("head_dim") or src["hidden_size"] // src["num_attention_heads"]
    return {
        "architectures": ["MixtralForCausalLM"], "model_type": "mixtral",
        "vocab_size": src["vocab_size"], "hidden_size": src["hidden_size"],
        "intermediate_size": src["intermediate_size"], "num_hidden_layers": src["num_hidden_layers"],
        "num_attention_heads": src["num_attention_heads"], "num_key_value_heads": src["num_key_value_heads"],
        "head_dim": hd, "max_position_embeddings": src["max_position_embeddings"],
        "rms_norm_eps": src["rms_norm_eps"], "rope_theta": src["rope_theta"], "hidden_act": "silu",
        "num_local_experts": src["num_local_experts"], "num_experts_per_tok": src["num_experts_per_tok"],
        "router_aux_loss_coef": src.get("router_aux_loss_coef", 0.01), "router_jitter_noise": 0.0,
        "output_router_logits": False, "sliding_window": None, "attention_dropout": 0.0,
        "tie_word_embeddings": False, "initializer_range": 0.02, "use_cache": True,
        "bos_token_id": 1, "eos_token_id": 2, "pad_token_id": 3, "torch_dtype": "bfloat16",
    }


def write_tokenizer(src: Path, out: Path):
    if (src / "tokenizer.model").resolve() != (out / "tokenizer.model").resolve():
        shutil.copy(src / "tokenizer.model", out / "tokenizer.model")
    special = {"4": "<|im_start|>", "5": "<|im_end|>"}
    base = {"0": "<unk>", "1": "<s>", "2": "</s>", "3": "<pad>"}
    dec = {i: {"content": c, "lstrip": False, "normalized": False, "rstrip": False, "single_word": False,
               "special": True} for i, c in {**base, **special}.items()}
    json.dump({
        "tokenizer_class": "LlamaTokenizer", "legacy": False, "add_bos_token": False, "add_eos_token": False,
        "add_prefix_space": True, "bos_token": "<s>", "eos_token": "<|im_end|>", "unk_token": "<unk>",
        "pad_token": "<pad>", "additional_special_tokens": ["<|im_start|>", "<|im_end|>"],
        "added_tokens_decoder": dec, "chat_template": CHAT_TEMPLATE, "clean_up_tokenization_spaces": False,
        "model_max_length": 2048, "sp_model_kwargs": {},
    }, open(out / "tokenizer_config.json", "w"), indent=1, ensure_ascii=False)
    json.dump({"bos_token": "<s>", "eos_token": "<|im_end|>", "unk_token": "<unk>", "pad_token": "<pad>",
               "additional_special_tokens": ["<|im_start|>", "<|im_end|>"]},
              open(out / "special_tokens_map.json", "w"), indent=1)
    json.dump({"bos_token_id": 1, "eos_token_id": [5, 2], "pad_token_id": 3, "do_sample": True,
               "temperature": 0.7, "top_p": 0.9, "repetition_penalty": 1.1, "max_new_tokens": 512},
              open(out / "generation_config.json", "w"), indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--move", action="store_true")
    ap.add_argument("--keep", default="", help="--move 여도 남길 원본 조각 이름(쉼표)")
    a = ap.parse_args()
    src, out = Path(a.src), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    keep = {x for x in a.keep.split(",") if x}
    cfg = mixtral_config(json.load(open(src / "config.json")))
    files = sorted(src.glob("*.safetensors"))
    wmap, total = {}, 0
    for f in files:
        with safe_open(str(f), "pt") as r:
            tensors = {rename(k): r.get_tensor(k) for k in r.keys()}
        name = f.name
        save_file(tensors, str(out / name), metadata={"format": "pt"})
        for k, t in tensors.items():
            wmap[k] = name
            total += t.numel() * t.element_size()
        if a.move and name not in keep:
            f.unlink()
        print(f"  {name}: {len(tensors)}개", flush=True)
    json.dump({"metadata": {"total_size": total}, "weight_map": dict(sorted(wmap.items()))},
              open(out / "model.safetensors.index.json", "w"), indent=1)
    json.dump(cfg, open(out / "config.json", "w"), indent=1)
    write_tokenizer(src, out)
    print(f"끝: {len(wmap)}개 가중치, {total / 1e9:.2f} GB → {out}")


if __name__ == "__main__":
    main()
