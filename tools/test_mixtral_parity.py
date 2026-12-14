"""YUA ↔ Mixtral 변환이 숫자까지 같은지 시험.

[1] 작은 무작위 YUA → export_mixtral → MixtralForCausalLM: 로짓 같음 (왼쪽 패딩 묶음 포함)
[2] 생성: 같은 프롬프트에 그리디로 같은 글
[3] 대화 틀: Mixtral 폴더 tokenizer 의 chat_template 숫자 == 학습 코드(render+통째 변환) 숫자
[4] (--real YUA_HF_DIR) 진짜 가중치 앞 2층: YUA vs Mixtral 로짓 같음

python tools/test_mixtral_parity.py [--real /home/user/yua_hf]
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import torch
from safetensors import safe_open
from transformers import AutoConfig, AutoModelForCausalLM, AutoTokenizer, MixtralConfig, MixtralForCausalLM

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FAIL = []


def check(name, ok, info=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {info}")
    if not ok:
        FAIL.append(name)


def tiny_yua(dst: Path, src_hf: Path):
    cfg = AutoConfig.from_pretrained(str(src_hf), trust_remote_code=True)
    for k, v in dict(hidden_size=64, intermediate_size=96, num_hidden_layers=3, num_attention_heads=4,
                     num_key_value_heads=2, head_dim=16).items():
        setattr(cfg, k, v)
    torch.manual_seed(0)
    m = AutoModelForCausalLM.from_config(cfg, trust_remote_code=True).float()
    with torch.no_grad():   # 노름·라우터를 1 이 아닌 값으로 → 이름 섞임을 잡게
        for n, p in m.named_parameters():
            if p.dim() == 1 or "router" in n:
                p.copy_(torch.randn_like(p) * 0.5 + (1.0 if p.dim() == 1 else 0.0))
    m.save_pretrained(str(dst))
    for f in ["configuration_yua.py", "modeling_yua.py", "tokenizer.model"]:
        shutil.copy(src_hf / f, dst / f)
    return m.eval()


def export(src: Path, out: Path, extra=()):
    r = subprocess.run([sys.executable, str(HERE / "export_mixtral.py"), str(src), str(out), *extra],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def logits(m, ids, am=None):
    with torch.no_grad():
        return m(input_ids=ids, attention_mask=am).logits.float()


def test_tiny(src_hf: Path):
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        yua = tiny_yua(td / "yua", src_hf)
        export(td / "yua", td / "mix")
        mix = MixtralForCausalLM.from_pretrained(str(td / "mix"), torch_dtype=torch.float32).eval()
        g = torch.Generator().manual_seed(1)
        ids = torch.randint(6, 128000, (3, 17), generator=g)
        d = (logits(yua, ids) - logits(mix, ids)).abs().max().item()
        check("[1] 로짓 같음 (작은 모델)", d < 1e-4, f"최대차 {d:.2e}")
        am = torch.ones_like(ids)
        am[0, :5] = 0
        am[2, :9] = 0
        a, b = logits(yua, ids, am), logits(mix, ids, am)
        d2 = max((a[i, am[i].bool()] - b[i, am[i].bool()]).abs().max().item() for i in range(3))
        check("[1] 로짓 같음 (왼쪽 패딩 묶음)", d2 < 1e-4, f"최대차 {d2:.2e}")
        p = ids[:1, :6]
        gy = yua.generate(p, max_new_tokens=12, do_sample=False, repetition_penalty=1.0, pad_token_id=3)
        gm = mix.generate(p, max_new_tokens=12, do_sample=False, repetition_penalty=1.0, pad_token_id=3)
        check("[2] 그리디 생성 같음", torch.equal(gy, gm), str(gm[0, 6:].tolist()))
        test_template(td / "mix")


def test_template(mix_dir: Path):
    tok = AutoTokenizer.from_pretrained(str(mix_dir), use_fast=False)
    msgs = [{"role": "user", "content": "3 더하기 4는?\n줄바꿈 포함"}]
    via_tpl = tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=True)
    # 학습 코드(yua_rsi.py)와 같은 방식
    from transformers import LlamaTokenizer
    tk = LlamaTokenizer(str(mix_dir / "tokenizer.model"), legacy=False, add_bos_token=False, add_eos_token=False,
                        add_prefix_space=True)
    tk.add_special_tokens({"additional_special_tokens": ["<|im_start|>", "<|im_end|>"]})
    render = "".join(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>" for m in msgs) + "<|im_start|>assistant\n"
    mine = tk.encode(render, add_special_tokens=False)
    check("[3] chat_template == 학습 코드 질문 숫자", list(via_tpl) == mine, f"{len(mine)}토큰")
    import sentencepiece as spm
    sp = spm.SentencePieceProcessor(model_file=str(mix_dir / "tokenizer.model"))
    orig = sp.Encode(render)[1:]          # 사전학습 원본 (특수 토큰 앞 외톨이 '▁' 제외)
    check("[3] chat_template == 사전학습 원본 토크나이저", list(via_tpl) == orig)
    plain = "The capital of France is\n서울"
    check("[3] 일반 글 == 원본 (맨앞 ▁)", tok.encode(plain, add_special_tokens=False) == sp.Encode(plain))
    check("[3] 끝 토큰 <|im_end|>", tok.eos_token_id == 5 and tok.convert_tokens_to_ids("<|im_start|>") == 4)


def test_real(yua_hf: Path):
    """진짜 가중치 앞 2층만 꺼내 두 모델에 넣고 비교 (메모리 아끼기)."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        part = td / "yua2"
        part.mkdir()
        cfg = json.load(open(yua_hf / "config.json"))
        cfg["num_hidden_layers"] = 2
        json.dump(cfg, open(part / "config.json", "w"))
        for f in ["configuration_yua.py", "modeling_yua.py", "tokenizer.model"]:
            shutil.copy(yua_hf / f, part / f)
        for f in ["model-embed.safetensors", "model-head.safetensors", "model-layer-00.safetensors",
                  "model-layer-01.safetensors"]:
            (part / f).symlink_to(yua_hf / f)
        ix = json.load(open(yua_hf / "model.safetensors.index.json"))
        wm = {k: v for k, v in ix["weight_map"].items()
              if not k.startswith("model.layers.") or int(k.split(".")[2]) < 2}
        json.dump({"metadata": {}, "weight_map": wm}, open(part / "model.safetensors.index.json", "w"))
        yua = AutoModelForCausalLM.from_pretrained(str(part), trust_remote_code=True, torch_dtype=torch.float32).eval()
        export(part, td / "mix2")
        mix = MixtralForCausalLM.from_pretrained(str(td / "mix2"), torch_dtype=torch.float32).eval()
        tok = AutoTokenizer.from_pretrained(str(td / "mix2"), use_fast=False)
        ids = torch.tensor([tok.encode("The capital of France is Paris. 한국의 수도는 서울이다.", add_special_tokens=False)])
        a, b = logits(yua, ids), logits(mix, ids)
        d = (a - b).abs().max().item()
        same = (a.argmax(-1) == b.argmax(-1)).float().mean().item()
        check("[4] 진짜 가중치 2층 로짓 같음", d < 1e-3, f"최대차 {d:.2e}, 1등 일치 {same * 100:.0f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="/home/user/yua_hf", help="modeling/tokenizer 를 가져올 YUA HF 폴더")
    ap.add_argument("--real", default="")
    a = ap.parse_args()
    test_tiny(Path(a.src))
    if a.real:
        test_real(Path(a.real))
    print("결과:", "모두 통과" if not FAIL else f"실패 {FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
