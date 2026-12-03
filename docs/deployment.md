# Deployment

Total Recall runs in Docker and reads Markdown decks from `recall-cards/` on
the server. You can copy or sync the files there yourself, or let the app pull
them from a [Git repository](#optional-git-sync). Review history is stored
separately in `recall-data/reviews.db`.

## First deployment

Install Docker Engine and Docker Compose 2.24.4 or newer. Clone the application
repository and enter its directory (or enter your existing checkout):

```sh
git clone git@github.com:jvanlier/total-recall.git total-recall
cd total-recall
```

### Use a directory of cards

From the application checkout, create the mount directories:

```sh
mkdir -p recall-cards/cards recall-data
```

Copy or sync your Markdown decks into `recall-cards/cards/`. Keep any scheduler
configuration in `recall-cards/.recall/config.toml` and preserve paths to images
relative to their deck files. If `recall-cards/cards/` does not exist, the app
scans `recall-cards/` itself. If switching from Git sync, reuse the existing
`recall-cards/` and `recall-data/` directories as-is; adding an empty `cards/`
subdirectory would hide decks stored at the root.

Create `compose.override.yaml` next to `compose.yaml` to disable the app's Git
sync and replace the default mounts, which include Git credentials:

```yaml
services:
  recall:
    environment:
      RECALL_GIT_SYNC: "0"
    volumes: !override
      - ./recall-cards:/cards:ro
      - ./recall-data:/data:rw
```

Docker Compose loads this override automatically. The cards directory does not
need to be a Git checkout, and no GitHub token is required. Copy or sync updates
into the directory on the host; the app picks them up on subsequent deck loads.

The container runs as UID 1000. Make sure that user can read the cards and
traverse their directories, and can write to `recall-data/`. If needed, set
ownership of the data directory before starting the service:

```sh
sudo chown -R 1000:1000 recall-data
```

### Start the service

Optionally, create a `.env` file next to `compose.yaml` to override the defaults:

```dotenv
PORT=8000
TZ=Europe/Amsterdam
```

Build and start the service:

```sh
docker compose up -d
```

It serves on `http://server:8000` by default. The health endpoint is `/healthz`.

## Optional Git sync

To let the app pull from a private GitHub cards repository, use the base
`compose.yaml` without the directory-only override above. The base configuration
mounts the entire clone at `/cards` with write access for `git pull --ff-only`.
Do not make local commits in the server clone.

Create a [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new)
in GitHub. Set the resource owner to the cards repository's owner, select only
that repository, and grant **Contents: Read-only**. GitHub grants **Metadata:
Read-only** automatically. Set an expiration and, if the organization requires
approval, wait for it before cloning.

From the application checkout, save the token to `secrets/github_pat` and
make it readable by the container's UID 1000. Paste it at the hidden prompt:

```sh
mkdir -p recall-cards recall-data secrets
chmod 700 secrets
bash -c 'umask 077; read -rsp "GitHub token: " token &&
  printf "\n" >&2 && test -n "$token" && printf "%s\n" "$token" > secrets/github_pat'
sudo chmod 600 secrets/github_pat
sudo chown 1000:1000 secrets/github_pat
sudo chown -R 1000:1000 recall-cards recall-data
```

The container mounts the file read-only and supplies the token to Git for
HTTPS requests to `github.com`. Do not put the token in `.env`, the remote
URL, or the image.

Build the image:

```sh
docker compose build
```

For a new deployment, clone into the empty `recall-cards/` directory through
the container so the clone uses the same credentials as later pulls. Replace
the URL with your own repository:

```sh
docker compose run --rm recall git clone \
  https://github.com/jvanlier/total-recall-cards.git /cards
```

If you already have an SSH deployment, keep the existing clone and change its
remote instead of cloning again:

```sh
docker compose run --rm recall git -C /cards remote set-url origin \
  https://github.com/jvanlier/total-recall-cards.git
```

Then [start the service](#start-the-service). If you migrated from SSH, verify
that it pulls successfully before revoking the old deploy key in GitHub and
removing the old SSH secret files. Git pull failures appear on the deck-list
page and in the application logs.

## Backups

`recall-data/reviews.db` holds the complete review history and is not in Git,
so include it in the server's backups. Also back up `recall-cards/` if the server
holds your only copy. To take a consistent database copy while the app is running:

```sh
docker compose exec recall python -c \
  "import sqlite3; sqlite3.connect('/data/reviews.db').backup(sqlite3.connect('/data/backup.db'))"
```

## Updates

CI builds the image but does not publish it, so this checkout uses a local
build. Pull the application changes, rebuild, and restart the service:

```sh
git pull --ff-only
docker compose build --pull
docker compose up -d
```

If a published image is configured later by adding an `image:` entry to
`compose.yaml`, use `docker compose pull` instead of `docker compose build
--pull`, then run `docker compose up -d`.

## Logs

Follow the application logs with:

```sh
docker compose logs -f recall
```
