"""YUA(Mixtral 형식) → GGUF. llama.cpp 의 convert_hf_to_gguf.py 를 그대로 쓰되 한 가지만 바꿈:

tokenizer.ggml.add_space_prefix = False
  YUA 대화는 항상 특수 토큰(<|im_start|>)으로 시작한다. 원본 sentencepiece 는 특수 토큰 뒤 글에 '▁'를 안 붙이는데
  llama.cpp 는 기본값이면 붙여서 'user' → '▁user' 가 됨 (학습과 달라짐).

--pad-ffn N (선택)
  전문가 중간 크기 5461 은 32·256 으로 안 나눠져 llama.cpp 가 그 부품을 4·8비트로 못 줄이고 16비트로 둔다.
  0 을 채워 N 의 배수(256 → 5632)로 늘린다: w1·w3 에 0 행, w2 에 0 열 → silu(0)·0 = 0 이라 계산 결과는 정확히 같음.

python tools/hf_to_gguf_yua.py LLAMA_CPP_DIR MIXTRAL_DIR [--pad-ffn 256] --outtype q8_0 --outfile yua.gguf
"""
import runpy
import sys
from pathlib import Path

llama = Path(sys.argv.pop(1)).resolve()
PAD = 0
if "--pad-ffn" in sys.argv:
    i = sys.argv.index("--pad-ffn")
    PAD = int(sys.argv[i + 1])
    del sys.argv[i:i + 2]
sys.path.insert(0, str(llama / "gguf-py"))
sys.path.insert(0, str(llama))
import gguf  # noqa: E402

_orig = gguf.GGUFWriter.add_tokenizer_model


def _patched(self, model):
    _orig(self, model)
    self.add_add_space_prefix(False)


gguf.GGUFWriter.add_tokenizer_model = _patched

if PAD:
    import torch  # noqa: E402
    from conversion.base import ModelBase  # noqa: E402

    _load = ModelBase.load_hparams
    _get = ModelBase.get_tensors
    FF = {}

    def _padded(n):
        return -(-n // PAD) * PAD

    def _load_hparams(*a, **k):
        hp = _load(*a, **k)
        if hp and "intermediate_size" in hp:
            FF["old"] = hp["intermediate_size"]
            hp["intermediate_size"] = FF["new"] = _padded(hp["intermediate_size"])
        return hp

    def _get_tensors(self):
        for name, t in _get(self):
            extra = FF.get("new", 0) - FF.get("old", 0)
            if extra and (name.endswith(".w1.weight") or name.endswith(".w3.weight")):
                t = torch.nn.functional.pad(t, (0, 0, 0, extra))      # (ff, d) → 0 행 추가
            elif extra and name.endswith(".w2.weight"):
                t = torch.nn.functional.pad(t, (0, extra))            # (d, ff) → 0 열 추가
            yield name, t

    ModelBase.load_hparams = staticmethod(_load_hparams)
    ModelBase.get_tensors = _get_tensors
sys.argv[0] = str(llama / "convert_hf_to_gguf.py")
runpy.run_path(sys.argv[0], run_name="__main__")
