#!/usr/bin/env bash
# Shows (default) or grants (--apply) the minimal rights the board's service account needs in a NEW project:
#   roles/cloudbuild.builds.builder   deploy from source (otherwise 403 storage.objects.get)
#   roles/datastore.user              Firestore read and write (otherwise the board answers http_500 / 403)
#   roles/storage.objectAdmin on the recordings bucket only (photos, recordings)
# Granting rights is a security change: SETUP.md says to ask the owner first. After granting, the service is restarted
# (new revision), because a running instance keeps answering 403 until it is replaced.
# Usage: board/grant-roles.sh <instance> [--apply]
set -euo pipefail
INSTANCE="${1:?usage: board/grant-roles.sh <instance> [--apply]}"; APPLY="${2:-}"
CONF="$HOME/.config/octo/$INSTANCE.json"
[[ -f "$CONF" ]] || { echo "Configuration missing: $CONF" >&2; exit 1; }
cfg() { python3 -c "import json;print(json.load(open('$CONF')).get('$1',''))"; }
PROJECT=$(cfg project); REGION=$(cfg region); SERVICE=$(cfg service); BUCKET=$(cfg bucket)
PNUM=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
SA="serviceAccount:$PNUM-compute@developer.gserviceaccount.com"
missing=0
has_project_role() { gcloud projects get-iam-policy "$PROJECT" --flatten=bindings --filter="bindings.role=$1 AND bindings.members:$SA" --format='value(bindings.role)' | grep -q .; }
for role in roles/cloudbuild.builds.builder roles/datastore.user; do
  if has_project_role "$role"; then echo "OK       $role"
  else
    echo "MISSING  $role (project)"; missing=1
    [[ "$APPLY" == "--apply" ]] && gcloud projects add-iam-policy-binding "$PROJECT" --member="$SA" --role="$role" --condition=None >/dev/null && echo "         granted"
  fi
done
if gcloud storage buckets describe "gs://$BUCKET" --project "$PROJECT" >/dev/null 2>&1; then
  if gcloud storage buckets get-iam-policy "gs://$BUCKET" --format=json | python3 -c "import json,sys;b=json.load(sys.stdin).get('bindings',[]);sys.exit(0 if any(x['role']=='roles/storage.objectAdmin' and '$SA' in x['members'] for x in b) else 1)"; then
    echo "OK       roles/storage.objectAdmin on gs://$BUCKET"
  else
    echo "MISSING  roles/storage.objectAdmin on gs://$BUCKET"; missing=1
    [[ "$APPLY" == "--apply" ]] && gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member="$SA" --role=roles/storage.objectAdmin >/dev/null && echo "         granted"
  fi
else
  echo "NOTE     bucket gs://$BUCKET does not exist yet: run this script again after the first deploy"
fi
if [[ "$APPLY" == "--apply" ]] && gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROJECT" >/dev/null 2>&1; then
  gcloud run services update "$SERVICE" --region "$REGION" --project "$PROJECT" --update-env-vars "OCTO_RESTART=$(date +%s)" --quiet >/dev/null && echo "Service restarted (new revision)."
fi
exit $missing
