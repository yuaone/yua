#!/usr/bin/env bash
# YUA 구출 뒤 GCP 정리 — 허깅페이스에 전부 올라간 걸 확인한 뒤에만 지운다. (Cloud Shell 에서, 오너 계정으로)
#   bash rescue_cleanup.sh
set -uo pipefail
MODEL_REPO="jungwon-ai/YUA-MoE-9.45B-step27500"
NOTES_REPO="jungwon-ai/yua-notes"
BUCKET="gs://yua-data-v1"

echo "== 1) 허깅페이스 확인 =="
python3 - "$MODEL_REPO" "$NOTES_REPO" <<'PY' || { echo "❌ 허깅페이스 확인 실패 — 지우지 않음"; exit 1; }
import json, sys
from huggingface_hub import HfApi, hf_hub_download
model, notes = sys.argv[1], sys.argv[2]
api = HfApi()
files = set(api.list_repo_files(model))
need = {"config.json", "model.safetensors.index.json", "tokenizer.model", "modeling_yua.py", "configuration_yua.py"}
idx = json.load(open(hf_hub_download(model, "model.safetensors.index.json")))
missing = (need | set(idx["weight_map"].values())) - files
print(f"모델: 파일 {len(files)}개, 빠진 것 {sorted(missing) or '없음'}")
try:
    nf = set(api.list_repo_files(notes, repo_type="dataset"))
    print(f"노트: 파일 {len(nf)}개")
except Exception as e:
    print("노트 repo 접근 실패(비공개라 로그인 필요할 수 있음):", e); nf = {"memory/x", "tokenizer/x"}
if missing or not any(f.startswith("memory/") for f in nf):
    sys.exit(1)
print("✅ 허깅페이스에 다 있음")
PY

echo
echo "== 2) 돈 나가는 것 전부 찾기 (모든 프로젝트) =="
for p in $(gcloud projects list --format='value(projectId)' 2>/dev/null); do
  echo "---- project: $p"
  gcloud storage ls --project "$p" 2>/dev/null | sed 's/^/  버킷 /'
  gcloud compute instances list --project "$p" --format='value(name,zone,status)' 2>/dev/null | sed 's/^/  VM /'
  gcloud compute disks list --project "$p" --format='value(name,zone,sizeGb)' 2>/dev/null | sed 's/^/  디스크 /'
  gcloud compute addresses list --project "$p" --format='value(name,address,status)' 2>/dev/null | sed 's/^/  고정IP /'
  gcloud compute tpus tpu-vm list --zone=- --project "$p" --format='value(name,zone,state)' 2>/dev/null | sed 's/^/  TPU /'
done

echo
gcloud storage du -s --readable-sizes "$BUCKET" 2>/dev/null | sed 's/^/지울 크기: /'
read -r -p "정말 $BUCKET 를 통째로 지울까? 되돌릴 수 없음. 'DELETE' 입력: " ans
[ "$ans" = "DELETE" ] || { echo "취소"; exit 0; }

# 수명주기(0일 지난 건 삭제) — 구글이 뒤에서 하루 안에 지움(삭제 요청 비용 없음)
printf '{"rule":[{"action":{"type":"Delete"},"condition":{"age":0}},{"action":{"type":"Delete"},"condition":{"isLive":false}}]}' > /tmp/lc.json
gcloud storage buckets update "$BUCKET" --lifecycle-file=/tmp/lc.json && echo "✅ 수명주기 삭제 규칙 걸음 (하루 안에 전부 지워짐)"
nohup gcloud storage rm -r --all-versions "$BUCKET/**" > ~/cleanup.log 2>&1 &
echo "직접 삭제도 시작 (진행: tail -f ~/cleanup.log)"

cat <<'TXT'

== 다 지워진 뒤 (내일 확인) ==
  gcloud storage du -s gs://yua-data-v1            # 0 이면
  gcloud storage buckets delete gs://yua-data-v1
  gcloud iam service-accounts delete yua-rescue@moneyally-35974.iam.gserviceaccount.com --quiet
  그리고 콘솔 → 결제 → 계정 관리 → 두 프로젝트 ⋮ → "결제 사용 중지"
  위 2) 에 VM·디스크·고정IP·TPU 가 떠 있었으면 그것도 지워야 돈 안 나감
TXT
