#!/bin/bash
# Baixa os CSVs da Caixa a partir deste servidor (o Radware bloqueia os runners
# do GitHub), consolida e publica no master. Pensado para cron:
#   17 */6 * * * /root/.caixa-imoveis-cron/scripts/baixar_local.sh >> /root/caixa-cron.log 2>&1
# Usa um clone próprio (nunca mexe no diretório de trabalho do desenvolvedor).
set -uo pipefail
export HOME=/root GIT_TERMINAL_PROMPT=0 GIT_PAGER=cat PYTHONUNBUFFERED=1
REPO_URL=https://github.com/xnetinho/caixa-imoveis
DIR=/root/.caixa-imoveis-cron

exec 9>/tmp/caixa-baixar-local.lock
flock -n 9 || { echo "$(date -u +%FT%TZ) já em execução — saindo"; exit 0; }

echo "=== $(date -u +%FT%TZ) início ==="
[ -d "$DIR/.git" ] || git clone -q "$REPO_URL" "$DIR" || exit 1
cd "$DIR" || exit 1
git config user.name  "caixa-bot-local"
git config user.email "caixa-bot-local@users.noreply.github.com"
git fetch -q origin master && git reset -q --hard origin/master || exit 1

python3 scripts/pipeline.py || true   # exit 1 só quando NENHUMA UF baixou

FRESH_UFS=$(python3 -c "
import json
s=json.load(open('.github/state/_status.json'))['status']
print(','.join(sorted(u for u,v in s.items() if v.get('ok'))))")
if [ -z "$FRESH_UFS" ]; then
  echo "nenhuma UF baixou — sem commit"; exit 0
fi
echo "UFs frescas: $FRESH_UFS"
CHANGED=$(FRESH_UFS="$FRESH_UFS" python3 scripts/consolidar.py | tee /dev/stderr | sed -n 's/.*changed=\(\w*\).*/\1/p' | tail -1)
if [ "$CHANGED" != "true" ]; then
  echo "sem dados novos (changed=${CHANGED:-?}) — sem commit"; exit 0
fi

git add -A data/ .github/state/
N=$(python3 -c "import json; print(json.load(open('.github/state/_status.json'))['ufs_ok'])")
git commit -q -m "data: atualização $(date -u +%Y-%m-%d) [ufs] — $N UFs (local)"
# se o geocode do Actions empurrou no meio, descarta e deixa o próximo ciclo refazer
git push -q origin master && echo "push ok" || echo "push falhou (master mudou) — próximo ciclo refaz"
