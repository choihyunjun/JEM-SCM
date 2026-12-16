#!/usr/bin/env bash
# 운영 DB 매일 자동 백업. 사본을 떠서 검사하고 압축한 뒤, 성공했을 때만 오래된 사본을 지운다.
# 실행: bash scripts/db_backup.sh   (예약은 scripts/crontab.recommended 참고)
# 되살리기: gunzip -c <사본>.gz > 임시파일 → 서비스 멈춤 → db.sqlite3 교체 → 서비스 시작
set -euo pipefail

PROJECT="${SCM_PROJECT_DIR:-/var/www/scm_project}"
DEST="${SCM_BACKUP_DIR:-/var/backups/scm_project/daily}"
KEEP_DAYS="${SCM_BACKUP_KEEP_DAYS:-7}"
MIN_FREE_GB="${SCM_BACKUP_MIN_FREE_GB:-6}"

exec 9>/var/lock/scm_db_backup.lock
flock -n 9 || { echo "$(date '+%F %T') skip: already running"; exit 0; }

mkdir -p "$DEST"
chmod 700 "$DEST"

free_gb=$(df -BG --output=avail "$DEST" | tail -1 | tr -dc '0-9')
if [ "$free_gb" -lt "$MIN_FREE_GB" ]; then
  echo "$(date '+%F %T') FAIL: free space ${free_gb}GB < ${MIN_FREE_GB}GB"
  exit 1
fi

stamp=$(date +%Y%m%d_%H%M%S)
tmp="$DEST/.db_${stamp}.sqlite3.tmp"
out="$DEST/db_${stamp}.sqlite3.gz"
trap 'rm -f "$tmp" "$out.tmp"' EXIT

# sqlite 백업 기능으로 뜬다 (쓰는 중인 DB를 그냥 복사하면 깨진 사본이 될 수 있다)
nice -n 15 ionice -c3 python3 - "$PROJECT/db.sqlite3" "$tmp" <<'PY'
import sqlite3, sys
src = sqlite3.connect('file:%s?mode=ro' % sys.argv[1], uri=True, timeout=60)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst, pages=20000, sleep=0.05)
src.close()
result = dst.execute('pragma quick_check').fetchone()[0]
tables = dst.execute("select count(*) from sqlite_master where type='table'").fetchone()[0]
dst.close()
if result != 'ok' or tables < 50:
    sys.exit('check failed: %s, tables %s' % (result, tables))
PY

nice -n 15 ionice -c3 gzip -c "$tmp" > "$out.tmp"
gzip -t "$out.tmp"
mv "$out.tmp" "$out"
chmod 600 "$out"
rm -f "$tmp"

# 새 사본이 만들어진 뒤에만 오래된 것을 지운다. 이 폴더의 자동 사본만 대상이다.
find "$DEST" -maxdepth 1 -type f -name 'db_*.sqlite3.gz' -mtime +"$((KEEP_DAYS - 1))" -delete

echo "$(date '+%F %T') OK: $(basename "$out") $(du -h "$out" | cut -f1), kept $(find "$DEST" -maxdepth 1 -name 'db_*.sqlite3.gz' | wc -l)"
