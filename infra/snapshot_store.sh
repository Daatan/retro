#!/bin/bash
# Where the Oracul's atlas and state snapshots are kept (retro#1264). Sourced by
# snapshot_atlas.sh, snapshot_state.sh, restore_atlas.sh and restore_state.sh, and run by
# gce_cutover.sh (check, restore, batch's write probe). The only file that names a cloud CLI for
# them: moving the snapshots again means a new branch here and a new SNAPSHOT_STORE_URL, nothing
# else. Same shape as news-indexer's deploy/backup-store.sh.
#
#   gs://<bucket>  Google Cloud Storage, the default since retro#1264. The bucket is in
#                  Daatan/platform gcp/storage.tf: snapshots/ expires after 30 days, and only the
#                  VM's own service account (vm-oracul) can write it.
#   s3://<bucket>  the store until then, truthmachine-atlas-snapshots-272007598366, reached
#                  through the AWS bridge. Kept so an older snapshot can still be read:
#                  SNAPSHOT_STORE_URL=s3://truthmachine-atlas-snapshots-272007598366
#
# ATLAS_SNAPSHOT_BUCKET, the old setting (an S3 bucket name), still works and means
# s3://<that bucket>. Every function takes object keys relative to the bucket.

if [ -z "${SNAPSHOT_STORE_URL:-}" ]; then
  if [ -n "${ATLAS_SNAPSHOT_BUCKET:-}" ]; then
    SNAPSHOT_STORE_URL="s3://${ATLAS_SNAPSHOT_BUCKET}"
  else
    SNAPSHOT_STORE_URL="gs://oracul-atlas-snapshots-654644841675"
  fi
fi
SNAPSHOT_STORE_URL="${SNAPSHOT_STORE_URL%/}"
case "$SNAPSHOT_STORE_URL" in
  gs://*) STORE_KIND=gs ;;
  s3://*) STORE_KIND=s3 ;;
  *) echo "SNAPSHOT_STORE_URL must start with gs:// or s3://, got: $SNAPSHOT_STORE_URL" >&2; exit 2 ;;
esac
STORE_REGION="${AWS_REGION:-eu-central-1}"

# gcloud is a snap on the VM, and /snap/bin is not on every PATH a unit or cron sets.
case ":$PATH:" in
  *:/snap/bin:*) ;;
  *) PATH="$PATH:/snap/bin" ;;
esac

# Local file -> object.
store_put() {
  if [ "$STORE_KIND" = gs ]; then
    gcloud storage cp --no-user-output-enabled "$1" "$SNAPSHOT_STORE_URL/$2"
  else
    aws s3 cp --region "$STORE_REGION" --only-show-errors "$1" "$SNAPSHOT_STORE_URL/$2"
  fi
}

# Object -> local file; "-" as the file streams it to stdout.
store_get() {
  if [ "$STORE_KIND" = gs ]; then
    gcloud storage cp --no-user-output-enabled "$SNAPSHOT_STORE_URL/$1" "$2"
  else
    aws s3 cp --region "$STORE_REGION" --only-show-errors "$SNAPSHOT_STORE_URL/$1" "$2"
  fi
}

# Exit 0 if the object exists.
store_exists() {
  if [ "$STORE_KIND" = gs ]; then
    gcloud storage objects describe "$SNAPSHOT_STORE_URL/$1" >/dev/null 2>&1
  else
    aws s3 ls --region "$STORE_REGION" "$SNAPSHOT_STORE_URL/$1" >/dev/null 2>&1
  fi
}

# The names (last path part) of the objects whose key starts with $1, one per line, unsorted.
# The prefix must not cross a "/" after its last one: "snapshots/state-" is fine.
store_list_names() {
  if [ "$STORE_KIND" = gs ]; then
    gcloud storage ls "$SNAPSHOT_STORE_URL/$1*" 2>/dev/null | sed 's|.*/||'
  else
    aws s3 ls --region "$STORE_REGION" "$SNAPSHOT_STORE_URL/$1" 2>/dev/null | awk '{print $4}'
  fi
}

# Epoch seconds of the object's last write. Fails, printing nothing, if it cannot be read.
store_mtime() {
  local t
  if [ "$STORE_KIND" = gs ]; then
    t=$(gcloud storage objects describe "$SNAPSHOT_STORE_URL/$1" --format='value(update_time)' 2>/dev/null) || return 1
  else
    t=$(aws s3api head-object --region "$STORE_REGION" --bucket "${SNAPSHOT_STORE_URL#s3://}" --key "$1" \
          --query LastModified --output text 2>/dev/null) || return 1
  fi
  # date -d "" is today's midnight, not an error.
  [ -n "$t" ] || return 1
  date -u -d "$t" +%s 2>/dev/null
}

# Deletes the object.
store_rm() {
  if [ "$STORE_KIND" = gs ]; then
    gcloud storage rm --no-user-output-enabled "$SNAPSHOT_STORE_URL/$1"
  else
    aws s3 rm --region "$STORE_REGION" --only-show-errors "$SNAPSHOT_STORE_URL/$1"
  fi
}
