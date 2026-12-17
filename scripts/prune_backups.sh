#!/usr/bin/env bash
# 오래된 백업 폴더를 지우고 최근 N개만 남긴다.
#
#   scripts/prune_backups.sh <백업 폴더> <남길 개수>
#
# 지우는 대상은 이름이 YYYYMMDD_HHMMSS 모양인 폴더뿐이다(scripts/backup.sh가 만드는 이름). 다른 파일이나
# 폴더는 건드리지 않는다. 남길 개수는 1 이상이어야 한다(0이면 방금 뜬 백업까지 지워 버리므로 받지 않는다).
set -euo pipefail

root="${1:-}"
keep="${2:-}"

if [ -z "$root" ] || [ -z "$keep" ]; then
  echo "사용법: $0 <백업 폴더> <남길 개수>" >&2
  exit 2
fi
case "$keep" in
  ''|*[!0-9]*) echo "남길 개수는 숫자여야 합니다: $keep" >&2; exit 2 ;;
esac
if [ "$keep" -lt 1 ]; then
  echo "남길 개수는 1 이상이어야 합니다." >&2
  exit 2
fi
if [ ! -d "$root" ]; then
  echo "백업 폴더가 없습니다: $root" >&2
  exit 2
fi

# 완전한 백업(manifest.txt가 있는 것)만 센다. 중간에 실패한 폴더가 '최근 N개'에 끼면 멀쩡한 옛 백업이 밀려 지워진다.
# 불완전한 폴더는 지금 진행 중인 백업일 수도 있으므로 지우지 않고 알리기만 한다. 심볼릭 링크는 건드리지 않는다.
complete=()
for name in $({ ls -1 "$root" | grep -E '^[0-9]{8}_[0-9]{6}$' || true; } | sort -r); do
  [ -d "$root/$name" ] && [ ! -L "$root/$name" ] || continue
  if [ -f "$root/$name/manifest.txt" ]; then
    complete+=("$name")
  else
    echo "불완전한 백업(manifest.txt 없음)은 건드리지 않습니다: $name" >&2
  fi
done

# 이름순이 곧 시간순이다. 최신 것부터 keep개를 남기고 나머지를 지운다.
for ((i = keep; i < ${#complete[@]}; i++)); do
  rm -rf -- "${root:?}/${complete[$i]}"
  echo "오래된 백업 삭제: ${complete[$i]}"
done
