#!/usr/bin/env bash
# YUA 구출 뒤 GCS 정리 — "허깅페이스에 전부 올라갔는지 확인한 뒤에만" 버킷을 지운다.
# 사용 (Cloud Shell):  bash rescue_cleanup.sh [모델repo] [노트repo]
set -euo pipefail
MODEL_REPO="${1:-jungwon-ai/YUA-MoE-9.45B-step27500}"
NOTES_REPO="${2:-jungwon-ai/yua-notes}"
BUCKET="gs://yua-data-v1"

echo "== 1) 허깅페이스에 모델이 완전히 올라갔는지 확인 =="
python3 - "$MODEL_REPO" "$NOTES_REPO" <<'PY'
import json, sys
from huggingface_hub import HfApi, hf_hub_download
model, notes = sys.argv[1], sys.argv[2]
api = HfApi()
files = set(api.list_repo_files(model))
need = {"config.json", "model.safetensors.index.json", "tokenizer.model", "modeling_yua.py", "configuration_yua.py"}
missing = need - files
idx = json.load(open(hf_hub_download(model, "model.safetensors.index.json")))
shards = set(idx["weight_map"].values())
missing_shards = shards - files
print(f"모델 repo 파일 {len(files)}개 / 조각 {len(shards)}개 필요")
nfiles = set(api.list_repo_files(notes, repo_type="dataset"))
notes_ok = any(f.startswith("memory/") for f in nfiles) and any("tokenizer" in f for f in nfiles)
print(f"노트 repo 파일 {len(nfiles)}개, memory/·tokenizer 포함: {notes_ok}")
if missing or missing_shards or not notes_ok:
    print("❌ 아직 빠진 것:", sorted(missing), sorted(missing_shards)[:5], "notes_ok=", notes_ok)
    sys.exit(1)
print("✅ 허깅페이스에 전부 있음 — 삭제해도 안전")
PY

echo
echo "== 2) 지울 대상 크기 (참고) =="
gsutil du -sh "$BUCKET" || true

echo
echo "== 3) 다른 프로젝트/버킷에 돈 새는 것 없나 =="
for p in $(gcloud projects list --format='value(projectId)' 2>/dev/null); do
  echo "-- project $p"; gcloud storage ls --project "$p" 2>/dev/null || true
done

echo
read -r -p "정말 $BUCKET 전체를 지울까? 되돌릴 수 없음. 'DELETE' 라고 치면 진행: " ans
[ "$ans" = "DELETE" ] || { echo "취소"; exit 0; }

echo "== 4) 삭제 시작 (백그라운드, 수 시간 걸릴 수 있음) =="
nohup gcloud storage rm -r --all-versions "$BUCKET/**" > ~/cleanup.log 2>&1 &
echo "진행 보기: tail -f ~/cleanup.log"

# 안전망: 수명주기 규칙(즉시 삭제) — rm 이 중간에 끊겨도 구글이 뒤에서 마저 지움
cat > /tmp/lifecycle.json <<'JSON'
{"rule":[{"action":{"type":"Delete"},"condition":{"age":0}}]}
JSON
gcloud storage buckets update "$BUCKET" --lifecycle-file=/tmp/lifecycle.json && echo "수명주기(age=0 삭제) 걸어둠"

echo
echo "다 지워지면:  gcloud storage buckets delete $BUCKET"
echo "그다음 콘솔 → 결제 → 계정 관리 → 프로젝트 결제 사용 중지(또는 계정 닫기)"
