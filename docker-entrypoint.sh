#!/bin/sh
set -eu

: "${RECALL_CARDS_DIR:=/cards}"

# Keep Git's global config writable even with a custom container UID.
export HOME=/tmp/recall-home
mkdir -p "$HOME"
git config --global --add safe.directory "$RECALL_CARDS_DIR"

# Read the token on demand, only for HTTPS requests to GitHub. Do not store it
# in Git config, the environment, or the remote URL.
git config --global credential.https://github.com.helper '!github_pat() {
    [ "$1" = get ] || return 0
    [ -f /run/secrets/github_pat ] && [ -r /run/secrets/github_pat ] || return 0
    IFS= read -r token < /run/secrets/github_pat || :
    [ -n "$token" ] || return 0
    printf "username=x-access-token\npassword=%s\n" "$token"
}
github_pat'

exec "$@"
