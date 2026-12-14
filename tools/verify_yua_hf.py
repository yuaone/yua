#!/usr/bin/env python3
"""변환된 YUA HF 모델이 '진짜 되는지' 숫자로 확인 (Kaggle T4×2 / Colab / 아무 GPU).

왜: 학습 loss 2.0(≈PPL 7~8)인 모델이 출력은 깨졌던 사건의 원인(QK-Norm 누락·토크나이저 불일치)을
     PPL 로 판정한다. 눈으로 "깨짐/안깨짐" 보는 대신 수치로.

판정 기준(대략):
  - PPL  5~30   : 정상 변환 (학습 곡선과 일치)
  - PPL  30~300 : 뭔가 어긋남(토크나이저 버전·BOS·라우팅 정규화 등) — 글은 대충 나옴
  - PPL  1000+  : 가중치/구조 불일치 (예전 깨짐 상태)

뮤테이션 검증: --ablate-qknorm 로 QK-Norm 을 일부러 끄면 PPL 이 폭발해야 한다.
  (안 폭발하면 QK-Norm 가중치가 제대로 안 들어간 것.)

사용 (Kaggle: Settings → Accelerator → GPU T4 x2 / 인터넷 ON):
  pip install -q transformers accelerate sentencepiece safetensors huggingface_hub
  python verify_yua_hf.py --repo jungwon-ai/YUA-MoE-9.45B-step27500
  python verify_yua_hf.py --repo jungwon-ai/YUA-MoE-9.45B-step27500 --ablate-qknorm   # 비교용
  python verify_yua_hf.py --repo ... --tokenizer tokenizer_v3.model                      # v2/v3 비교
"""
from __future__ import annotations

import argparse
import math
import time

import torch
from huggingface_hub import hf_hub_download
from sentencepiece import SentencePieceProcessor
from transformers import AutoConfig, AutoModelForCausalLM

TEXTS = {
    "ko_뉴스": "정부는 내년 상반기까지 전국 주요 도시의 대중교통 요금 체계를 개편하겠다고 밝혔다. "
              "이번 개편은 환승 할인 확대와 정기권 도입을 핵심으로 하며, 시민 부담을 줄이는 데 초점을 맞췄다.",
    "ko_일상": "오늘 아침에는 날씨가 꽤 쌀쌀해서 두꺼운 외투를 꺼내 입었다. 출근길 버스 안은 사람이 많았지만 "
              "창밖으로 보이는 단풍 덕분에 기분이 나쁘지 않았다.",
    "en_wiki": "The mitochondrion is a double-membrane-bound organelle found in most eukaryotic organisms. "
               "Mitochondria generate most of the cell's supply of adenosine triphosphate, used as a source of chemical energy.",
    "ja": "東京は日本の首都であり、政治・経済・文化の中心地です。多くの企業が本社を構え、世界中から観光客が訪れます。",
    "code": "def fibonacci(n):\n    if n < 2:\n        return n\n    return fibonacci(n - 1) + fibonacci(n - 2)\n\nprint(fibonacci(10))\n",
}
PROMPTS = ["한국의 수도는", "인공지능의 미래는", "The capital of France is", "def is_prime(n):"]


def nll(model, ids: list[int], device) -> tuple[float, int]:
    x = torch.tensor([ids], device=device)
    with torch.no_grad():
        logits = model(x).logits.float()
    lp = torch.log_softmax(logits[0, :-1], dim=-1)
    tgt = x[0, 1:]
    return float(-lp.gather(1, tgt[:, None]).sum()), int(tgt.numel())


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repo", required=True)
    p.add_argument("--tokenizer", default="tokenizer.model", help="repo 안 파일명 (tokenizer_v2.model / tokenizer_v3.model)")
    p.add_argument("--ablate-qknorm", action="store_true", help="QK-Norm 끄고 로드 (깨짐 재현용)")
    p.add_argument("--max-new", type=int, default=40)
    a = p.parse_args()

    sp = SentencePieceProcessor(model_file=hf_hub_download(a.repo, a.tokenizer))
    print(f"토크나이저 {a.tokenizer}: vocab={sp.GetPieceSize()} bos={sp.bos_id()} eos={sp.eos_id()}")

    cfg = AutoConfig.from_pretrained(a.repo, trust_remote_code=True)
    print(f"config: vocab={cfg.vocab_size} use_qk_norm={cfg.use_qk_norm} layers={cfg.num_hidden_layers}")
    if sp.GetPieceSize() != cfg.vocab_size:
        print(f"⚠️ 토크나이저 vocab({sp.GetPieceSize()}) ≠ 모델 vocab({cfg.vocab_size}) — 불일치!")
    if a.ablate_qknorm:
        cfg.use_qk_norm = False
        print("🧪 QK-Norm 끔 (ablation)")

    t0 = time.time()
    model = AutoModelForCausalLM.from_pretrained(
        a.repo, config=cfg, trust_remote_code=True, torch_dtype=torch.bfloat16, device_map="auto",
    ).eval()
    dev = next(model.parameters()).device
    print(f"모델 로드 {time.time() - t0:.0f}s, device={dev}")

    # --- PPL (BOS 있음/없음 둘 다 — 어느 쪽이 학습 설정과 맞는지 드러남)
    print("\n== PPL (낮을수록 좋음; 학습 loss 2.0 ≈ PPL 7.4) ==")
    for bos in (True, False):
        tot_nll = tot_n = 0
        rows = []
        for name, text in TEXTS.items():
            ids = ([sp.bos_id()] if bos else []) + sp.Encode(text)
            s, n = nll(model, ids, dev)
            rows.append(f"  {name:8s} ppl={math.exp(s / n):9.2f}  (nats/tok {s / n:.3f}, {n} tok)")
            tot_nll += s; tot_n += n
        print(f"[BOS={'O' if bos else 'X'}] 전체 ppl={math.exp(tot_nll / tot_n):.2f}")
        print("\n".join(rows))

    # --- 생성 (전체 id 를 한 번에 Decode → 바이트 조각 깨짐 없음)
    print("\n== 생성 (greedy) ==")
    for pr in PROMPTS:
        ids = [sp.bos_id()] + sp.Encode(pr)
        x = torch.tensor([ids], device=dev)
        with torch.no_grad():
            out = model.generate(x, max_new_tokens=a.max_new, do_sample=False,
                                 eos_token_id=sp.eos_id(), pad_token_id=sp.eos_id())
        new = out[0, len(ids):].tolist()
        print(f"  {pr!r} → {sp.Decode(new)!r}")

    print("\n== 생성 (sample t=0.7) ==")
    for pr in PROMPTS[:2]:
        ids = [sp.bos_id()] + sp.Encode(pr)
        x = torch.tensor([ids], device=dev)
        with torch.no_grad():
            out = model.generate(x, max_new_tokens=a.max_new, do_sample=True, temperature=0.7, top_p=0.9,
                                 eos_token_id=sp.eos_id(), pad_token_id=sp.eos_id())
        print(f"  {pr!r} → {sp.Decode(out[0, len(ids):].tolist())!r}")


if __name__ == "__main__":
    main()
