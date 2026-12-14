"""YUA 대화 형식과 글 정규화.

YUA 토크나이저(sentencepiece, nmt_nfkc)는 글을 NFKC 로 정규화하고 줄바꿈·탭을 띄어쓰기로 바꾼 뒤 자른다.
transformers(use_fast=False)·sentencepiece 는 이걸 자동으로 하지만 llama.cpp·Ollama 는 안 하므로,
그쪽에 글을 넣을 땐 normalize() 를 먼저 거치면 학습 때와 같은 토큰이 된다.
"""
import re
import unicodedata

IM_START, IM_END = "<|im_start|>", "<|im_end|>"
IM_START_ID, IM_END_ID = 4, 5
_WS = re.compile(r"[\n\r\t\v\f]")


def normalize(text: str) -> str:
    return _WS.sub(" ", unicodedata.normalize("NFKC", text))


def render(messages, add_generation_prompt: bool = True) -> str:
    """tokenizer_config.json 의 chat_template 과 같은 글 (역할 뒤 띄어쓰기)."""
    s = "".join(f"{IM_START}{m['role']} {m['content']}{IM_END}" for m in messages)
    return s + (f"{IM_START}assistant " if add_generation_prompt else "")
