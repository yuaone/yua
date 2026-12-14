<div align="center">

<img src="https://raw.githubusercontent.com/yuaone/yua/main/yua-image/yua-mascot.png" alt="YUA Mascot" width="320">

# YUA MoE 9.45B

### Open Multilingual Mixture-of-Experts Language Model

**9.45B Total | 2.7B Active per Token | 8 Experts | 16+ Languages | Drop-Upcycled MoE**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)
[![JAX](https://img.shields.io/badge/JAX-TPU_Optimized-red.svg)](https://github.com/jax-ml/jax)
[![Weights](https://img.shields.io/badge/Weights-step_27.5K_released-brightgreen.svg)](#training-status)
[![HuggingFace](https://img.shields.io/badge/🤗_HuggingFace-YUA--MoE--9.45B--step27500-yellow.svg)](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500)

[HuggingFace](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500) · [Model Card](docs/MODEL_CARD.md) · [Fine-Tuning Guide](docs/FINE_TUNING_GUIDE.md) · [Blog](https://medium.com/@dmsal020813/i-quit-waiting-for-gpt-and-built-my-own-llm-73a431fedfad)

</div>

---

## What is YUA?

YUA MoE 9.45B is a **multilingual Mixture-of-Experts language model** built on Google TPU v4-32 using free TRC (TPU Research Cloud) credits. The model was created through Drop-Upcycling (ICLR 2025) — a 1.93B dense transformer was first trained, then expanded to 9.45B MoE with 8 experts via partial weight re-initialization.

It uses 8 experts with top-2 routing, activating only **2.7B parameters per token** while maintaining the capacity of a 9.45B model. This means inference cost similar to a ~3B dense model, with quality closer to a ~7B model.

> **Built by one person, with $0 compute budget, trained on 16+ languages.**

---

## Architecture

```mermaid
graph LR
    A["Input<br/>Tokens"] --> B["Embedding<br/>128K × 2048"]
    B --> D["× 32 Layers"]
    
    subgraph D["× 32 Transformer Layers"]
        direction TB
        N1["RMSNorm"] --> ATT["GQA Attention<br/>32 heads, 8 KV<br/>QK-Norm + RoPE + Flash"]
        ATT --> R1["+ Residual"]
        R1 --> N2["RMSNorm"]
        N2 --> RT["Router → Top-2"]
        RT --> EX["8 Expert FFN<br/>(SwiGLU 2048→5461)"]
        EX --> R2["+ Residual"]
    end
    
    D --> E["RMSNorm"]
    E --> F["LM Head → 128K"]

    style ATT fill:#2196F3,color:#fff
    style RT fill:#FF9800,color:#fff
    style EX fill:#4CAF50,color:#fff
```

**How MoE routing works:** Each token goes through all 32 layers. At each layer, a router selects the top-2 experts out of 8. Only the selected experts compute — the rest stay idle. This means each token uses ~2.7B of the 9.45B total parameters.

```
Per token: Input → Embed → [RMSNorm → GQA(+RoPE) → RMSNorm → Route → 2/8 Experts → Residual] × 32 → LM Head
Active:    2.7B params (2 experts per layer)
Inactive:  6.75B params (6 idle experts per layer)
```

<details>
<summary><b>Detailed Architecture (from source code)</b></summary>

```
YuaModel (src/model/yua_model.py)
│
├─ TokenEmbedding (src/model/embeddings.py)
│   └─ nn.Embedding(128000, 2048) + optional RMSNorm
│
├─ × 32 TransformerBlock (src/model/transformer.py)
│   ├─ RMSNorm(2048, eps=1e-6)
│   ├─ CausalSelfAttention (src/model/attention.py)
│   │   ├─ Q: Linear(2048, 2048)  — 32 heads × 64 dim
│   │   ├─ K: Linear(2048, 512)   — 8 KV heads (GQA)
│   │   ├─ V: Linear(2048, 512)   — 8 KV heads (GQA)
│   │   ├─ O: Linear(2048, 2048)
│   │   ├─ QK-Norm: RMSNorm per head
│   │   ├─ RoPE (θ=500,000)
│   │   └─ Backend: auto (Flash > SDPA > manual)
│   ├─ + Residual
│   ├─ RMSNorm(2048, eps=1e-6)
│   ├─ MoE FFN (src/model/moe.py) — via create_ffn()
│   │   ├─ TopKRouter: Linear(2048, 8) → softmax → top-2
│   │   ├─ 8 × Expert SwiGLU FFN:
│   │   │   ├─ gate_proj: Linear(2048, 5461)
│   │   │   ├─ up_proj:   Linear(2048, 5461)
│   │   │   └─ down_proj:  Linear(5461, 2048)
│   │   ├─ Capacity limit + weight-priority token selection
│   │   └─ Aux loss: load balance + z-loss (fp32)
│   └─ + Residual
│
├─ RMSNorm(2048, eps=1e-6)
└─ LM Head: tied with embedding (2048 → 128000)

Loss = CE loss + MTP loss (optional) + MoE aux loss (layer-averaged)
```

</details>

### Specifications

| Component | Value |
|:---|:---|
| **Type** | Decoder-only Transformer + Sparse MoE |
| **Total Parameters** | 9.45B |
| **Active Parameters** | 2.7B per token |
| **Layers** | 32 |
| **Hidden Dim** (`d_model`) | 2,048 |
| **Attention** | 32 heads, 8 KV heads (GQA 4:1) |
| **Head Dim** | 64 |
| **Experts** | 8 per layer, top-2 routing |
| **FFN per Expert** | SwiGLU, dim 5,461 |
| **Vocabulary** | 128,000 (SentencePiece BPE + byte fallback) |
| **Position** | RoPE (θ=500,000) |
| **Norm** | RMSNorm (pre-norm) |
| **Attention Features** | QK-Norm, Flash Attention 2, GQA |
| **Context Length** | 2,048 (→ 256K planned via YaRN 2-stage) |
| **Precision** | bfloat16 |
| **License** | Apache 2.0 |

### Why MoE over Dense?

```
Dense 7B:  Every parameter fires for every token → 7B FLOPs/token
MoE 9.45B:  Only 2/8 experts fire → 2.7B FLOPs/token

Result: 3.4× more capacity at same compute cost
```

---

## Training Status

> ✅ **Pretraining stopped at MoE step 27,500** (TPU Research Cloud allocation ended). Weights released: [`jungwon-ai/YUA-MoE-9.45B-step27500`](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500)

| Metric | Value |
|:---|:---|
| **Final Step** | 27,500 (MoE phase) |
| **Loss** | ≈2.0 at stop |
| **Tokens Seen** | ~7B MoE + 42B dense prior |
| **Step Time** | 7.89 sec |
| **Throughput** | 66,400 tokens/sec |
| **TFLOP/s** | 71.8 per device |
| **Method** | Drop-Upcycling (ICLR 2025) from 1.93B dense |

Sanity-check perplexity (no BOS, `tools/yua_eval_local.py`): **11.6 overall** — code 2.2 · Japanese 5.6 · English 13.7 · Korean news 27.2.

### Why earlier exports produced garbled text (fixed)

The checkpoints were fine — the MaxText → HF conversion was not:

1. **Query scaling** — MaxText folds `1/sqrt(head_dim)` into the query kernel; HF attention divides at runtime. Export must multiply `q_proj` by `sqrt(64)=8` (exact in bf16). Missing it: PPL 160–200 → fixed: 11.6.
2. **No QK-Norm** — `use_qk_norm: true` is ignored by MaxText's `mixtral` decoder block; the checkpoint has no query/key norm. Turning it on at inference: PPL 43–55.
3. **Vocab 128,000** (not 128,008).
4. `modeling_yua.py`: causal mask kept when `attention_mask` is passed; correct RoPE positions with KV cache; works with `generate()`/`DynamicCache`.

Tools: `tools/dl_maxtext_local.py` (download), `tools/export_hf_from_local.py` (export), `tools/test_hf_parity.py` (HF vs MaxText-semantics parity, 2e-6).

---

## Quick Start

YUA has exactly the Mixtral architecture (it was trained with MaxText's `mixtral` decoder block), so it is published in
**standard Mixtral format** — plain `transformers`, vLLM, llama.cpp and Ollama load it with no custom code.
`tools/test_mixtral_parity.py` checks YUA ↔ Mixtral logits on the real weights (max diff 1.7e-6, top-1 100%).

| Repo | Format |
|:---|:---|
| [`jungwon-ai/YUA-MoE-9.45B-step27500-mixtral`](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500-mixtral) | Mixtral, fp16/bf16 safetensors (18.9 GB) |
| [`jungwon-ai/YUA-MoE-9.45B-step27500-GGUF`](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500-GGUF) | GGUF Q4_K_M (6.0 GB) + Ollama `Modelfile` |
| [`jungwon-ai/YUA-MoE-9.45B-step27500`](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500) | original YUA format (`trust_remote_code=True`) |

### transformers

```python
from transformers import AutoModelForCausalLM, AutoTokenizer

path = "jungwon-ai/YUA-MoE-9.45B-step27500-mixtral"
tok = AutoTokenizer.from_pretrained(path, use_fast=False)   # use_fast=False: exact SentencePiece normalization
model = AutoModelForCausalLM.from_pretrained(path, dtype="auto", device_map="auto")

msgs = [{"role": "user", "content": "인공지능의 미래는?"}]
ids = tok.apply_chat_template(msgs, add_generation_prompt=True, return_tensors="pt").to(model.device)
out = model.generate(ids, max_new_tokens=256, do_sample=True, temperature=0.7, top_p=0.9,
                     eos_token_id=[tok.eos_token_id, 2])
print(tok.decode(out[0, ids.shape[1]:], skip_special_tokens=True))
```

The base model (step 27,500) is not chat-tuned yet; chat-format fine-tuning is in progress (see *Self-Improvement*).

### `yua` command

```bash
pip install -e .
yua chat                                           # interactive chat (default: the Mixtral repo)
yua eval --data eval_math.jsonl                    # math accuracy, answers graded by code
yua export mixtral <YUA-HF dir> yua-mixtral
yua export gguf yua-mixtral yua-q4_k_m.gguf --llama-cpp ~/llama.cpp --quant Q4_K_M
```

### llama.cpp / Ollama (tested on CPU)

```bash
huggingface-cli download jungwon-ai/YUA-MoE-9.45B-step27500-GGUF --local-dir yua-gguf
./llama-completion -m yua-gguf/YUA-MoE-9.45B-step27500-Q4_K_M.gguf -p " The capital of France is" -n 64
# Ollama: cd yua-gguf && ollama create yua -f Modelfile && ollama run yua
```

| GGUF | Size | Perplexity on held-out chat text | Speed (4 CPU cores) |
|:---|:---|:---|:---|
| Q8_0 | 10.3 GB | 28.22 | ~7 tok/s |
| Q4_K_M | 6.0 GB | 28.55 (+1.2%) | faster |

Notes on the conversion (`tools/hf_to_gguf_yua.py`, a thin wrapper around llama.cpp's converter):
- The expert FFN size 5461 is not a multiple of 32/256, so llama.cpp could not quantize `w2`. The wrapper zero-pads the
  experts to 5632 — exact (`silu(0)·0 = 0`; verified identical perplexity in f32).
- `add_space_prefix = false`: SentencePiece adds no `▁` after special tokens, llama.cpp does by default.

### Tokenizer caveat

YUA's SentencePiece tokenizer uses `nmt_nfkc` normalization: text is NFKC-normalized and **newlines/tabs become
spaces** — the model has never seen a newline token, so code comes out on one line. `transformers` (`use_fast=False`)
does this automatically; llama.cpp does not, so normalize input first (`yua.text.normalize`). The chat template uses a
space after the role (identical tokens to `\n` under the original tokenizer).

### Tool Calling

YUA supports tool-augmented generation with an OpenAI-compatible tool calling API. The model can invoke external tools during generation, receive structured results, and continue reasoning.

See the full [Tool Call API Reference](docs/TOOL_CALL_API.md) for detailed specification.

```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "yua-9.45b-moe",
    "messages": [
      {"role": "user", "content": "What is sqrt(144) + cbrt(27)?"}
    ],
    "tools": [{
      "type": "function",
      "function": {
        "name": "calculate",
        "description": "Evaluate math expressions",
        "parameters": {
          "type": "object",
          "properties": {
            "expression": {"type": "string"}
          },
          "required": ["expression"]
        }
      }
    }]
  }'
```

**16 built-in tools:**

| Category | Tools | Approval Required |
|----------|-------|:-----------------:|
| **Search** | `web_search`, `url_fetch`, `http_request` | No / No / Yes |
| **Compute** | `calculator`, `calculate`, `execute`, `pytest` | No / No / Yes / Yes |
| **Files** | `file_read`, `file_write`, `pdf_read`, `json_parse`, `grep_search` | No / Yes / No / No / No |
| **System** | `shell`, `git_ops`, `datetime`, `unit_convert` | Yes / Mixed / No / No |

**Native format** (ChatML):
```
<tool_call>
{"name": "calculate", "arguments": {"expression": "sqrt(144) + 27**(1/3)"}}
</tool_call>
```

**Structured result:**
```json
{"id": "call_0001", "name": "calculate", "status": "success", "output": "15.0", "duration_ms": 0.3}
```

**Error handling** — parameters are validated against JSON Schema before execution. Errors include type (`invalid_params`, `timeout`, `execution_error`, etc.) and a human-readable message so the model can self-correct.

```json
{"id": "call_0001", "name": "calculate", "status": "error",
 "error": {"type": "invalid_params", "message": "missing required parameter: expression"},
 "duration_ms": 0.0}
```

---

## Training Details

### Data (987GB raw → 134B tokens, 477 ArrayRecord shards)

```mermaid
pie title Training Data Composition
    "Web (FineWeb, mC4, DCLM)" : 42
    "Math & Science" : 20
    "Code (The Stack, OpenCode)" : 13
    "Wikipedia (4 langs)" : 9
    "Books & Documents" : 9
    "Other (StackExchange, arXiv)" : 7
```

| Domain | Size | Languages |
|:---|---:|:---|
| Web crawl | 411 GB | ko, en, ja, zh + 12 langs (FineWeb2) |
| Math & Science | 200 GB | en, ja, zh |
| Code | 129 GB | Python, JS, Java, C++ + 28 langs |
| Wikipedia | 88 GB | ko, en, ja, zh |
| Books & Documents | 88 GB | en |
| Other | 71 GB | multilingual |
| **Total** | **987 GB** | **16+ languages** |

**Languages:** Korean, English, Japanese, Chinese, Arabic, Bengali, German, French, Hindi, Indonesian, Italian, Polish, Portuguese, Spanish, Thai, Turkish, Urdu, Vietnamese

### Infrastructure

| Setting | Value |
|:---|:---|
| **Framework** | [MaxText](https://github.com/AI-Hypercomputer/maxtext) (JAX/XLA) |
| **Hardware** | TPU v4-32 (4 hosts × 4 chips = 16 chips, 512 GB HBM) |
| **Optimizer** | AdamW (β₁=0.9, β₂=0.95, ε=1e-8, wd=0.1) |
| **Learning Rate** | 1e-4, cosine decay |
| **Warmup** | 0.5% of total steps |
| **Batch Size** | 8/device × 16 devices = 128 seqs (262K tok/step) |
| **Sequence Length** | 2,048 |
| **Gradient Clipping** | 1.0 |
| **MoE Aux Loss** | 0.01 |
| **Checkpointing** | Every 500 steps to GCS |
| **Compute Cost** | **$0** (Google TRC free credits) |

---

## Fine-Tuning

YUA MoE 9.45B supports LoRA, QLoRA, and full SFT fine-tuning. See the **[Fine-Tuning Guide](docs/FINE_TUNING_GUIDE.md)** for complete instructions including:

- **LoRA** — 20-24GB VRAM (RTX 3090/4090)
- **QLoRA** — 8-12GB VRAM (RTX 3060/4060)
- **Full SFT** — TPU or multi-GPU
- MoE-specific tips (router training, expert collapse prevention)

---

## Inference Options

| Engine | Status |
|:---|:---|
| transformers (Mixtral format) | ✅ tested — logits match the original YUA code |
| llama.cpp / GGUF | ✅ tested on CPU (see Quick Start) |
| Ollama | `Modelfile` in the GGUF repo (base model: plain completion template) |
| vLLM | Mixtral is supported; use `--tokenizer-mode slow`. Not yet tested on GPU |

```bash
vllm serve jungwon-ai/YUA-MoE-9.45B-step27500-mixtral --tokenizer-mode slow --dtype float16   # untested
```

---

## Self-Improvement (STaR) on free Kaggle GPUs

`train/yua_rsi.py` — one script for Kaggle T4×2 (fp16 LoRA; measured max activation ~730, far below the fp16 limit):

1. **SFT** — chat/code/math/translation data in the chat format above.
2. **STaR rounds** — for problems that have *only a final answer* (no human solution), YUA samples K solutions,
   code grades the final number (`yua/mathgrade.py`), only correct solutions are trained on, then re-evaluated.
3. **Evaluation** — 250 held-out math problems (EN 150 / KO 100), deduplicated against all training data
   (260 duplicates were removed).

On start it self-checks: batched == single generation, its loss == the model's loss, training tokens == inference tokens
== the original SentencePiece tokenizer; any mismatch stops the run before GPU time is spent.

`train/yua_star.py` — faster STaR loop: **vLLM** samples/evaluates (token ids in, token ids out, so the engine's tokenizer
never matters), PyTorch trains the LoRA, the LoRA is merged for the next round. Each phase runs as its own process so they
don't share GPU memory; vLLM is installed in a separate venv, and if it fails the same step falls back to HF `generate`.
LoRA adapters trained on the original YUA format are converted to Mixtral names automatically
(`train/test_star_local.py` checks YUA+LoRA == Mixtral+converted LoRA == merged model).

```bash
python train/prep_data.py <sft_data dir> kaggle_data     # → train_sft / star_pool / eval_math + yuamath.py
kaggle datasets create -p kaggle_data                     # private dataset
# push as a *notebook* (kernel_type "notebook", machine_shape "Gpu"): in our tests script-type GPU kernels
# pushed from the CLI sat in QUEUED for hours while the same code as a notebook started immediately.
# The notebook is one cell: runpy.run_path("/kaggle/input/.../yua_rsi.py") with the code shipped in the dataset.
```

---

## Benchmarks

> Full benchmarks not run yet. See the sanity-check perplexity in [Training Status](#training-status).

| Benchmark | Metric | YUA MoE 9.45B | OLMoE 7B | Phi-2 2.7B |
|:---|:---|:---:|:---:|:---:|
| MMLU | 5-shot | TBD | ~26% | ~50% |
| HellaSwag | 10-shot | TBD | — | ~73% |
| ARC-C | 25-shot | TBD | — | ~61% |
| HumanEval | pass@1 | TBD | — | ~48% |
| K-MMLU | 5-shot | TBD | — | — |

---

## Growth Roadmap

```mermaid
graph LR
    A["YUA 125M<br/>Dense<br/>✅ Complete"] --> B["YUA 1.3B<br/>Dense<br/>✅ Complete"]
    B --> C["YUA MoE 9.45B<br/>8 experts, top-2<br/>✅ Base released (27.5K)"]
    C --> D["YUA MoE 26B<br/>32 experts, top-4<br/>+ Shared Expert<br/>📋 Planned"]
    D --> E["YUA MoE 70B<br/>128 experts, top-8<br/>📋 Planned"]
    
    style A fill:#4CAF50,color:#fff
    style B fill:#4CAF50,color:#fff
    style C fill:#FF9800,color:#fff
    style D fill:#2196F3,color:#fff
    style E fill:#2196F3,color:#fff
```

### Scaling Strategy
- **MoE upcycling**: Add experts (8→32→128) + shared experts (DeepSeek style)
- **Depth stacking**: Add layers for deeper models
- **No width expansion**: Proven to cause symmetry issues (see our [research notes](docs/HANDOVER.md))

---

## Project Structure

```
yua/
├── yua/                     # `yua` command: chat · eval · export, chat format, math grader
├── train/                   # Kaggle SFT + self-improvement (STaR) script, data prep
├── src/model/               # original HF YUA format (configuration_yua.py, modeling_yua.py)
├── tools/
│   ├── export_mixtral.py        # YUA → standard Mixtral format
│   ├── hf_to_gguf_yua.py        # Mixtral → GGUF (llama.cpp), zero-pad + tokenizer fix
│   ├── test_mixtral_parity.py   # YUA ↔ Mixtral numerical parity + chat-template tokens
│   ├── dl_maxtext_local.py      # MaxText checkpoint → local safetensors
│   ├── export_hf_from_local.py  # → HF YUA format (q_proj ×8)
│   ├── yua_eval_local.py        # CPU reference implementation (MaxText semantics)
│   ├── test_hf_parity.py
│   └── tokenizer/               # SentencePiece tokenizer build tools
├── configs/                 # historical model configs
├── docs/
└── legacy/                  # earlier PyTorch engine & inference server — kept for reference,
                             # NOT compatible with the released weights
```

---

## Reproducibility

Everything is open:

| Artifact | Location |
|:---|:---|
| Training code | This repo |
| Training config | `configs/maxtext_yua_7b_moe.yml` |
| Weights (HF, bf16) | [`jungwon-ai/YUA-MoE-9.45B-step27500`](https://huggingface.co/jungwon-ai/YUA-MoE-9.45B-step27500) |
| Tokenizer | `yua_128k_v2` (included in the HF repo as `tokenizer.model`) |
| Raw data / GCS checkpoints | Archived (GCS bucket removed) |

---

## License

Apache License 2.0 — free for commercial and research use.

---

## Citation

```bibtex
@misc{yua2026moe,
    title   = {YUA MoE 9.45B: Open Multilingual Mixture-of-Experts Language Model},
    author  = {Jungwon Eom},
    year    = {2026},
    url     = {https://github.com/yuaone/yua},
    note    = {9.45B total, 2.7B active, 8 experts top-2,
               trained from scratch on 134B+ tokens, 16 languages,
               TPU v4-32, $0 compute (Google TRC)}
}
```

---

## Acknowledgments

This work was made possible by the generous support of the **Google TPU Research Cloud (TRC)** program, which provided free access to TPU v4-32 compute resources. We are deeply grateful for their commitment to supporting independent AI research.

- [Google TPU Research Cloud (TRC)](https://sites.research.google/trc/) — TPU v4-32 compute (Google Cloud Platform)
- [MaxText](https://github.com/AI-Hypercomputer/maxtext) — JAX training framework
- [Hugging Face](https://huggingface.co/) — Datasets & model hosting
- Open-source LLM community: [OLMoE](https://github.com/allenai/OLMoE), [DeepSeek](https://github.com/deepseek-ai), [Qwen](https://github.com/QwenLM), [Mistral](https://github.com/mistralai)

