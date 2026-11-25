#!/usr/bin/env bash
# Deploys the Octo board to Cloud Run. The service is publicly reachable (--allow-unauthenticated); access is enforced by the
# page itself: Google login only, only allowed_emails. In an organisation that restricts public principals, a project-level
# exception is needed first (see README.md).
# Usage: board/deploy.sh <instance> [--build-only]   (configuration: ~/.config/octo/<instance>.json)
# --build-only builds the classic page (static/index.html) and stops: no cloud call.
# Main UI: static/board.html; Classic/Passkey UI: page.html + configuration -> static/index.html.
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
CONF="$CONF" python3 -I - <<'PY'
import json, os, html, re
c = json.load(open(os.environ["CONF"]))
src = open("page.html", encoding="utf-8").read().replace("%%TITLE%%", html.escape(c.get("title", "Octo")))
# The main session is called "Brain" in the page source; the owner may have chosen another name (question 11).
src = src.replace("Brain", c.get("orchestrator", "Brain"))
# Header of the page: always "Octo" with the red dot, followed by the instance name in brackets. The name is the configuration key "name"
# (older configurations: a "header" other than "Octo" counts as the name); without a name there are no brackets.
label = (c.get("name") or "").strip() or ((c.get("header") or "").strip() if (c.get("header") or "Octo").strip() != "Octo" else "")
if label == "Octo": label = ""      # the product name itself is not shown twice
src = src.replace("%%HEADER%%", "Octo<span>.</span>" + (' <em class="inst">(' + html.escape(label) + ")</em>" if label else ""))
# arm_neustart: absolute path of the approved copy of bin/octo-arm-restart (a folder the run service approves); empty = no restart buttons
rs = c.get("arm_neustart") or ""
pub = {"aktionen": c.get("aktionen", []), "title": c.get("title", "Octo"), "arm_neustart": rs if re.fullmatch(r"/[A-Za-z0-9._/-]{1,300}", rs) and "/../" not in rs else ""}
# tabs / mehr (app step 2a): which tabs the bar shows, in order, and which sit under "More"; absent = all eight in the bar. A tab in
# neither list is off (the owner's own instance: the chat). A wrong value stops the build rather than guessing.
ALL_TABS = ["start", "bereiche", "rollen", "aufgaben", "zeit", "plan", "heute", "offen", "jobs", "geschaeft", "verlauf", "arms", "zahlen", "regeln"]
for key in ("tabs", "mehr"):
    v = c.get(key)
    if v is None: continue
    if not (isinstance(v, list) and all(isinstance(t, str) and t in ALL_TABS for t in v) and len(set(v)) == len(v)):
        raise SystemExit(f"configuration key {key}: a list of distinct tabs from {ALL_TABS}")
    pub[key] = v
# admin (rollout 2, the owner 11-16): true = Rules and passkey, notifications, the colour scheme and the whole change log live behind one
# entry "Admin" in the header, not in the bar; absent or false = as before
if "admin" in c:
    if not isinstance(c["admin"], bool): raise SystemExit("configuration key admin: true or false")
    pub["admin"] = c["admin"]
# theme (the owner 2026-11-12): "light" or "dark" fixes the colour scheme for this instance; absent or "auto" = the device decides
theme = c.get("theme", "auto")
if theme not in ("auto", "light", "dark"): raise SystemExit('configuration key theme: "auto", "light" or "dark"')
# stopps (the owner 2026-11-13): one "Stop" button per automatic job that acts in the owner's name; a tap writes a stop (no passkey), restarting
# needs the signed switch of the same name (bin/tafel-kill-check). [{"name": "<switch name>", "label": "<what it stops>"}], at most 6.
st = c.get("stopps", [])
if not (isinstance(st, list) and len(st) <= 6 and all(isinstance(x, dict) and set(x) == {"name", "label"} and isinstance(x["name"], str) and re.fullmatch(r"[a-z0-9-]{1,40}", x["name"])
        and isinstance(x["label"], str) and re.fullmatch(r"[A-Za-z0-9 .,&'()-]{1,40}", x["label"]) for x in st)): raise SystemExit('configuration key stopps: a list of {"name", "label"}')
if st: pub["stopps"] = st
# sprache (the owner 2026-11-15, Brain): one language per operation. The eight terms and the Stufe words stay German as terms; the frame and the
# target version's views follow this key (a two-letter code with its table sprachen/<code>.json; absent = "en").
sp = c.get("sprache", "en")
if not (isinstance(sp, str) and re.fullmatch(r"[a-z]{2}", sp)): raise SystemExit('configuration key sprache: a two-letter language code with a table sprachen/<code>.json ("en" needs none)')
pub["sprache"] = sp
if label: pub["name"] = label
# zielbild (the target picture, 2026-11-16): {"stapel": ["08:00", "13:00"] (the two batches a day), "tagesziel": 5 (cards a day at most),
# "vorschlaege": {"<Rolle>": "<how Octo would make its cards fewer>"}} for the views Bereiche and Deine Zeit. Absent = no batch line, goal 5.
zb = c.get("zielbild", {})
def firma_ok(f):          # rollout 2: {"bereich": "<name>", "karten_tag" / "laeufe_fehler": {"traeger": "<Rolle>", "moved_by": ["<Aufgabe id>"], "ziel": n}}
    if f is None: return True
    if not (isinstance(f, dict) and set(f) <= {"bereich", "karten_tag", "laeufe_fehler"} and isinstance(f.get("bereich"), str) and 0 < len(f["bereich"]) <= 60): return False
    for k in ("karten_tag", "laeufe_fehler"):
        x = f.get(k)
        if x is None: continue
        if not (isinstance(x, dict) and set(x) <= {"traeger", "moved_by", "ziel"} and isinstance(x.get("traeger"), str) and 0 < len(x["traeger"]) <= 40
                and isinstance(x.get("moved_by"), list) and 1 <= len(x["moved_by"]) <= 10 and all(isinstance(i, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}", i) for i in x["moved_by"])
                and isinstance(x.get("ziel"), int) and not isinstance(x.get("ziel"), bool) and 0 <= x["ziel"] <= 1000): return False
    return True
if not (isinstance(zb, dict) and set(zb) <= {"stapel", "tagesziel", "vorschlaege", "firma"} and firma_ok(zb.get("firma"))
        and all(isinstance(x, str) and re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", x) for x in zb.get("stapel", [])) and len(zb.get("stapel", [])) <= 4
        and (isinstance(zb.get("tagesziel", 5), int) and not isinstance(zb.get("tagesziel", 5), bool) and 1 <= zb.get("tagesziel", 5) <= 50)
        and isinstance(zb.get("vorschlaege", {}), dict) and all(isinstance(k, str) and len(k) <= 40 and isinstance(v, str) and len(v) <= 300 for k, v in zb.get("vorschlaege", {}).items())):
    raise SystemExit('configuration key zielbild: {"stapel": ["HH:MM", ...], "tagesziel": n, "vorschlaege": {"<Rolle>": "<text>"}, "firma": {"bereich": "<name>", "karten_tag"|"laeufe_fehler": {"traeger", "moved_by": [ids], "ziel": n}}}')
if zb: pub["zielbild"] = zb
texte = {}
if sp != "en":          # one table per language (board/locales/<lang>.json, English source text -> translation)
    try: texte = {k: v for k, v in json.load(open(os.path.join("locales", sp + ".json"), encoding="utf-8")).items() if not k.startswith("_") and isinstance(v, str)}
    except (OSError, ValueError): raise SystemExit(f"configuration key sprache: no table board/locales/{sp}.json")
if "tabs" in pub and not pub["tabs"]: raise SystemExit("configuration key tabs: at least one tab")
if set(pub.get("tabs", [])) & set(pub.get("mehr", [])): raise SystemExit("configuration keys tabs and mehr: a tab in both")
head = ('<!doctype html><html lang="' + sp + '"' + ('' if theme == "auto" else f' data-theme="{theme}"') + '><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,interactive-widget=resizes-content">'
        '<link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="' + ("#f5f4f0" if theme == "light" else "#0d0d0d") + '">'
        '<script>window.OCTO_CONFIG=' + json.dumps(pub).replace("</", "<\\/") + ';window.OCTO_TEXT=' + json.dumps(texte, ensure_ascii=False).replace("</", "<\\/") + ';</script>'
        '<script src="/shim.js"></script><script src="/stt.js"></script></head><body>')
open("static/index.html", "w", encoding="utf-8").write(head + src + "</body></html>")
PY

[[ "${2:-}" == "--build-only" ]] && { echo "Built static/index.html (--build-only), nothing deployed."; exit 0; }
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
