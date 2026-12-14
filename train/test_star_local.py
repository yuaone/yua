"""yua_star.py 로컬 시험 (GPU 없이, 작은 무작위 모델).

[1] 옛 YUA 형식 LoRA → Mixtral 이름 변환: YUA+LoRA == Mixtral+변환LoRA == 합친 Mixtral (로짓)
[2] 토큰: Tok.build 앞부분 == Tok.chat_prompt == HF chat_template (Mixtral 폴더)
[3] loop 전체 (HF 엔진, 채점 다 맞음 가정): 2라운드 끝까지, 어댑터·결과 파일

python train/test_star_local.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import torch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "train"))
import test_mixtral_parity as P  # noqa: E402
import yua_star as S  # noqa: E402

FAIL = []


def check(name, ok, info=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {info}", flush=True)
    if not ok:
        FAIL.append(name)


def make_yua_lora(yua_dir, dst):
    """작은 YUA 에 LoRA(전문가 gate/up/down 포함)를 만들고 B 를 무작위로 → 효과가 큰 어댑터."""
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM
    m = AutoModelForCausalLM.from_pretrained(str(yua_dir), trust_remote_code=True, torch_dtype=torch.float32)
    m = get_peft_model(m, LoraConfig(r=4, lora_alpha=8, target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                                                                         "gate_proj", "up_proj", "down_proj"]))
    torch.manual_seed(3)
    with torch.no_grad():
        for n, p in m.named_parameters():
            if "lora_B" in n:
                p.copy_(torch.randn_like(p) * 0.2)
    m.save_pretrained(str(dst))
    return m.eval()


def main():
    src_hf = Path("/home/user/yua_hf")
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        P.tiny_yua(td / "yua", src_hf)
        P.export(td / "yua", td / "mix")
        yl = make_yua_lora(td / "yua", td / "lora_yua")
        S.adapter_to_mixtral(str(td / "lora_yua"), str(td / "lora_mix"))
        from peft import PeftModel
        from transformers import MixtralForCausalLM
        mix = MixtralForCausalLM.from_pretrained(str(td / "mix"), torch_dtype=torch.float32)
        ml = PeftModel.from_pretrained(mix, str(td / "lora_mix")).eval()
        ids = torch.randint(6, 128000, (2, 13), generator=torch.Generator().manual_seed(5))
        with torch.no_grad():
            a, b = yl(input_ids=ids).logits, ml(input_ids=ids).logits
            base = MixtralForCausalLM.from_pretrained(str(td / "mix"), torch_dtype=torch.float32)(input_ids=ids).logits
        d = (a - b).abs().max().item()
        effect = (a - base).abs().max().item()
        check("[1] YUA+LoRA == Mixtral+변환LoRA", d < 1e-4, f"차이 {d:.1e} (LoRA 효과 {effect:.2f})")
        subprocess.run([sys.executable, str(ROOT / "train" / "yua_star.py"), "merge", "--model", str(td / "mix"),
                        "--adapter", str(td / "lora_mix"), "--out", str(td / "merged")], check=True,
                       capture_output=True)
        with torch.no_grad():
            c = MixtralForCausalLM.from_pretrained(str(td / "merged"), torch_dtype=torch.float32)(input_ids=ids).logits
        keep = [i for i in range(a.shape[-1]) if i != S.IM_E]   # im_end 줄은 합칠 때 </s> 로 고침 (fix_im_end)
        d2 = (a[..., keep] - c[..., keep]).abs().max().item()
        check("[1] 합친 모델 == LoRA 붙인 모델 (im_end 빼고)", d2 < 1e-3, f"차이 {d2:.1e}")
        d3 = (c[..., S.IM_E] - c[..., S.EOS]).abs().max().item()
        check("[1] 합친 모델의 im_end == </s> (멈출 수 있음)", d3 < 1e-5, f"차이 {d3:.1e}")

        tok = S.Tok(str(td / "mix"))
        from transformers import AutoTokenizer
        hf = AutoTokenizer.from_pretrained(str(td / "mix"), use_fast=False)
        q = "3 더하기 4는?\n줄바꿈"
        tpl = hf.apply_chat_template([{"role": "user", "content": q}], add_generation_prompt=True, tokenize=True)
        full, lab = tok.build(q, "<think>3+4=7</think> Final answer: 7")
        cp = tok.chat_prompt(q)
        check("[2] chat_prompt == HF chat_template", list(tpl) == cp)
        check("[2] 학습 앞부분 == chat_prompt, 정답만 학습", full[:len(cp)] == cp and all(x == -100 for x in lab[:len(cp)])
              and lab[-1] == S.IM_E)

        data = Path("/tmp/claude-0/s/783295093802/scratchpad/kg/data")
        env = dict(os.environ, YUA_DATA=str(data), YUA_TEST_GRADE_ALL="1")
        out = td / "loop"
        r = subprocess.run([sys.executable, str(ROOT / "train" / "yua_star.py"), "loop", "--model", str(td / "mix"),
                            "--adapter", str(td / "lora_yua"), "--out", str(out), "--backend", "hf", "--rounds", "2",
                            "--k", "2", "--star-n", "4", "--eval-n", "4", "--max-new", "40", "--train-sec", "60"],
                           env=env, capture_output=True, text=True, timeout=1800)
        ev = json.load(open(out / "results.json"))["events"] if (out / "results.json").exists() else []
        names = [e["name"] for e in ev]
        print("   ", names)
        if r.returncode:
            print(r.stderr[-1500:])
        check("[3] loop 2라운드 끝까지", names.count("train") == 2 and names[-1] == "done" and "eval_r2" in names)
        check("[3] 옛 YUA 어댑터 자동 변환해서 시작", "adapter_start" in names and (out / "adapter_start").exists())
        check("[3] 최종 어댑터 저장", (out / "adapter" / "adapter_model.safetensors").exists())
    print("결과:", "모두 통과" if not FAIL else f"실패 {FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
