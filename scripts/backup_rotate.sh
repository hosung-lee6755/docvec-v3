#!/usr/bin/env bash
# 정기 백업용 래퍼. 백업을 뜨고, 성공한 뒤에만 오래된 백업을 지워 최근 N개만 남긴다.
#
#   scripts/backup_rotate.sh
#
# 환경 변수
#   BACKUP_ROOT   백업을 모아 둘 폴더. 기본값 backups (저장소 폴더 기준)
#   BACKUP_KEEP   남길 백업 개수. 기본값 7 (매일 돌리면 일주일치)
#
# 백업이 실패하면 거기서 멈추고 아무것도 지우지 않는다. 그래서 실패가 이어지는 동안에도 마지막 성공 백업은
# 남는다. 이 스크립트를 주기적으로 부르는 방법은 docs/유지보수_가이드.md의 '정기 백업'에 있다.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="${BACKUP_ROOT:-backups}"
KEEP="${BACKUP_KEEP:-7}"

mkdir -p "$ROOT"
bash scripts/backup.sh "$ROOT/$(date +%Y%m%d_%H%M%S)"
bash scripts/prune_backups.sh "$ROOT" "$KEEP"
