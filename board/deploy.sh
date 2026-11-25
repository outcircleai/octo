#!/usr/bin/env bash
# Deploys the Octo board to Cloud Run. The service is publicly reachable (--allow-unauthenticated); access is enforced by the
# page itself: Google login only, only allowed_emails. In an organisation that restricts public principals, a project-level
# exception is needed first (see README.md).
# Usage: board/deploy.sh <instance> [--build-only]   (configuration: ~/.config/octo/<instance>.json)
# Main UI: static/board.html (single clean v3 UI — no legacy /classic build).
set -euo pipefail
INSTANCE="${1:?usage: board/deploy.sh <instance> [--build-only]}"   # no default instance: nothing personal is assumed
CONF="$HOME/.config/octo/$INSTANCE.json"
[[ -f "$CONF" ]] || { echo "Configuration missing: $CONF (template: config/octo.example.json)" >&2; exit 1; }
cfg() { python3 -I -c "import json,sys;c=json.load(open('$CONF'));v=c.get('$1','');print(','.join(v) if isinstance(v,list) else v)"; }
PROJECT=$(cfg project); REGION=$(cfg region); SERVICE=$(cfg service); BUCKET=$(cfg bucket)
EMAILS=$(python3 -I -c "import json;c=json.load(open('$CONF'));v=c.get('allowed_emails',[]);print(' '.join(str(x).strip() for x in (v if isinstance(v,list) else [v]) if str(x).strip()))")
CLIENT_ID=$(cfg google_client_id); DGSECRET=$(cfg deepgram_secret); VOICE=$(cfg voice); VOICE=${VOICE:-aura-2-julius-de}
DGHOST=$(python3 -I -c "import json;v=str(json.load(open('$CONF')).get('deepgram_host') or '').strip().lower();print(v if v in ('api.deepgram.com','api.eu.deepgram.com') else '')")
if [[ -z "$DGHOST" ]]; then
  RAW_DG=$(python3 -I -c "import json;v=json.load(open('$CONF')).get('deepgram_host');print('' if v in (None,'') else str(v))")
  [[ -z "$RAW_DG" ]] || echo "WARNING: ignoring invalid deepgram_host='$RAW_DG' (allowed: api.deepgram.com, api.eu.deepgram.com)" >&2
  if [[ "$REGION" == europe-* ]]; then DG_EFFECTIVE="api.eu.deepgram.com"; else DG_EFFECTIVE="api.deepgram.com"; fi
else
  DG_EFFECTIVE="$DGHOST"
fi
CSP_IMG_HOSTS=$(python3 -I -c "import json;c=json.load(open('$CONF'));h=(c.get('core') or {}).get('csp_img_hosts') or [];print(' '.join(x for x in h if isinstance(x,str)))")
STOPPS_B64=$(python3 -I -c "import base64,json;c=json.load(open('$CONF'));print(base64.b64encode(json.dumps(c.get('stopps') or []).encode()).decode())")
ENABLED_MODULES=$(python3 -I -c "import json;c=json.load(open('$CONF'));m=c.get('enabled_modules') or (c.get('core') or {}).get('enabled_modules') or [];print(' '.join(str(x).strip().lower() for x in m if isinstance(x,str) and x.strip()))")
CANON=$(python3 -I -c "import json,re;u=(json.load(open('$CONF')).get('url') or '').strip().rstrip('/');print(u if re.match(r'^https://[a-z0-9][a-z0-9.-]*\$',u) else '')")   # official address: other hosts are redirected there
SDIR=$(python3 -I -c "import json,os;print(os.path.expanduser(json.load(open('$CONF'))['secret_dir']))")

cd "$(dirname "$0")"
if [[ ! -f "$SDIR/session_secret" ]]; then
  mkdir -p "$SDIR"; chmod 700 "$SDIR"
  python3 -I -c "import secrets,pathlib,os;p=pathlib.Path('$SDIR/session_secret');p.write_text(secrets.token_urlsafe(32));os.chmod(p,0o600)"
  echo "New session secret created in $SDIR"
fi
SEC=$(cat "$SDIR/session_secret")

echo "==> Building page ($INSTANCE)"; echo "    official address (CANONICAL_URL): ${CANON:-none: no redirect}"; echo "    Deepgram host: $DG_EFFECTIVE (region: $REGION)"
if [[ -d "../modules/chrome-bridge/extension" ]]; then
  CANON="$CANON" python3 -I - <<'PY'
import json, os, zipfile
z = zipfile.ZipFile("static/octo-chrome-bridge.zip", "w", zipfile.ZIP_DEFLATED)
for r, _, fs in os.walk("../modules/chrome-bridge/extension"):
    for f in fs:
        p = os.path.join(r, f)
        z.write(p, os.path.relpath(p, "../modules/chrome-bridge/extension"))
canon = (os.environ.get("CANON") or "").strip().rstrip("/")
if canon:
    z.writestr("config.json", json.dumps({"boardUrl": canon}, indent=2) + "\n")
z.close()
PY
fi
[[ "${2:-}" == "--build-only" ]] && { echo "Build check OK (--build-only), nothing deployed."; exit 0; }
[[ -n "$CLIENT_ID" ]] || echo "WARNING: google_client_id is empty in $CONF: login will not work until you set it." >&2
./grant-roles.sh "$INSTANCE" || echo "Note: rights of the service account are incomplete (see above); run board/grant-roles.sh $INSTANCE --apply" >&2

gcloud storage buckets describe "gs://$BUCKET" --project "$PROJECT" >/dev/null 2>&1 \
  || gcloud storage buckets create "gs://$BUCKET" --project "$PROJECT" --location "$REGION" --uniform-bucket-level-access --quiet

# The dictation key is optional: bind it only if the secret exists (the board runs without dictation otherwise)
SECRET_LIST=()
if gcloud secrets describe "$DGSECRET" --project "$PROJECT" >/dev/null 2>&1; then
  SECRET_LIST+=("DEEPGRAM_API_KEY=$DGSECRET:latest")
else
  echo "Note: secret $DGSECRET is missing, dictation and read-aloud stay off (optional Deepgram key)."
fi
SECRETS=()
if [ ${#SECRET_LIST[@]} -gt 0 ]; then SECRETS=(--set-secrets "$(IFS=,; echo "${SECRET_LIST[*]}")"); fi

echo "==> Deploying $SERVICE to $REGION"
gcloud run deploy "$SERVICE" --source . --region "$REGION" --project "$PROJECT" \
  --allow-unauthenticated --min-instances 0 --max-instances 2 --memory 512Mi --cpu 1 \
  --concurrency 40 --timeout 60 "${SECRETS[@]}" \
  --set-env-vars "SESSION_SECRET=$SEC,ALLOWED_EMAILS=$EMAILS,GOOGLE_CLIENT_ID=$CLIENT_ID,BUCKET=$BUCKET,TTS_VOICE=$VOICE,CANONICAL_URL=$CANON,CSP_IMG_HOSTS=$CSP_IMG_HOSTS,STOPPS_B64=$STOPPS_B64,ENABLED_MODULES=$ENABLED_MODULES,DEPLOY_REGION=$REGION,DEEPGRAM_HOST=$DGHOST" --quiet

URL=$(gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROJECT" --format='value(status.url)')
PNUM=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
ORIGIN="https://$SERVICE-$PNUM.$REGION.run.app"
if [ -z "$CANON" ]; then
  python3 - "$CONF" "$ORIGIN" <<'PY'
import json, sys
p, origin = sys.argv[1], sys.argv[2]
c = json.load(open(p, encoding="utf-8"))
if not c.get("url"):
    c["url"] = origin
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(c, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
PY
  gcloud run services update "$SERVICE" --region "$REGION" --project "$PROJECT" --update-env-vars "CANONICAL_URL=$ORIGIN" --quiet >/dev/null 2>&1 || true
  echo "  Saved url=$ORIGIN to $CONF and set CANONICAL_URL."
fi
echo; echo "  Board: $ORIGIN"
echo "  Add this exact address as 'Authorized JavaScript origin' in your Google OAuth client."
echo "  ($URL answers too, but Google login fails there unless that origin is also registered.)"
