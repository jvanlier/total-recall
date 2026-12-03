# Deployment

Total Recall runs in Docker and syncs Markdown decks from a private GitHub
repository over HTTPS. The server keeps a clone in `recall-cards/` and stores
review history separately in `recall-data/reviews.db`.

## First deployment

Install Docker Engine and the Docker Compose plugin. Clone the application
repository and enter its directory (or enter your existing checkout):

```sh
git clone git@github.com:jvanlier/total-recall.git total-recall
cd total-recall
```

### Set up GitHub authentication

If you do not have a cards repository yet, follow the
[cards repository guide](cards-repo.md).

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

### Set up the cards checkout

Optionally, create a `.env` file next to `compose.yaml` to override the defaults:

```dotenv
PORT=8000
TZ=Europe/Amsterdam
```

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

### Start the service

```sh
docker compose up -d
```

It serves on `http://server:8000` by default. The health endpoint is `/healthz`.
The app syncs with `git pull --ff-only`; push edits to GitHub instead of making
local commits in the server clone. Git pull failures appear on the deck-list
page and in the application logs.

If you migrated from SSH, verify that the app pulls successfully before
revoking the old deploy key in GitHub and removing the old SSH secret files.

## Backups

`recall-data/reviews.db` holds the complete review history and is not in Git,
so include it in the server's backups. To take a consistent database copy
while the app is running:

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
