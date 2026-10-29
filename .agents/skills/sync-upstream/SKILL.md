---
name: sync-upstream
description: Sync this ZCode fork with upstream multica-ai/multica, rebuild the local Desktop GUI + daemon CLI, and redeploy the cloud self-host server. Use when asked to "update from upstream", "sync with the original repo", "pull in the new multica release", "update the self-host server", "check the auto-update", or after an upstream release/tag lands.
metadata:
  version: "1.2.0"
---

# Sync fork with upstream + rebuild local Desktop/CLI + redeploy self-host

This fork (`feat/zcode-app-runtime` on origin `tornado404/multica`) carries the
ZCode runtime integration on top of `upstream` (`multica-ai/multica`).
Updating means: rebase the fork onto the new upstream tip, then rebuild and
reinstall the two artifacts this machine runs — the `multica` daemon CLI and
the Multica.app desktop bundle (which embeds its own copy of the CLI) — and
roll the cloud self-host deployment (a low-spec server that must never build)
to fork images built on this Mac.

## Run the script

```bash
bash scripts/sync-upstream.sh                  # rebase onto upstream/main + rebuild + reinstall
bash scripts/sync-upstream.sh --base v0.4.33   # pin to a release tag instead
bash scripts/sync-upstream.sh --skip-rebase    # after manually resolving conflicts
```

The script rebase-stops on conflict and exits 3. Do NOT blindly take either
side — apply the fork conventions below, `git rebase --continue` until done,
then re-run with `--skip-rebase` to finish verification/build/install.

## Conflict-resolution conventions

Nearly every conflict is one of these shapes. Resolve in this order of
preference: union > upstream > fork.

1. **Runtime/provider lists** (SupportedTypes, launchHeaders, agents probes,
   `defaultAgentCommandNames`, i18n landing copy, docs tables, logo switch
   cases): take the **union** — upstream's new runtimes (dsh, mcode, dim,
   zeroclaw, …) plus `zcode`. Watch for:
   - Go map literals and sorted `.txt` lists: duplicates are compile/logic
     errors — dedupe.
   - `New()`'s default error message: keep upstream's `strings.Join` form.
   - Landing-page copy counts ("N supported coding tools"): the count must
     equal the list length after the union (recount, don't trust either side).
   - Docs paragraphs that both sides rewrote: keep upstream's version and
     append the fork's ZCode-specific sentences; drop duplicated lead-ins.

2. **Migration numbering** (the most common hard failure): the fork's
   `server/migrations/<N>_runtime_profile_add_zcode.{up,down}.sql` must be
   renumbered to **upstream_max + 1** whenever upstream has taken `N`. After
   renaming:
   - The `.up.sql` CHECK whitelist = upstream's *latest* whitelist + `zcode`
     (copy the list from upstream's highest `*_runtime_profile_add_*` file).
   - The `.down.sql` = upstream's latest whitelist unchanged.
   - Update the migration-number comment in `server/pkg/agent/agent.go`
     (SupportedTypes doc) and pin sets in
     `server/pkg/agent/agent_supported_types_test.go`.
   - Historical "renumber to NNN" fork commits become empty → `git rebase
     --skip` them.

3. **Upstream refactors of shared signatures**: upstream may change helpers
   the fork calls (e.g. `ListModels` now takes a `Command`, discovery
   helpers take `runtimeCmd Command` not `executablePath string`). Adapt
   fork call sites to the new signature; keep fork logic unchanged.

## Machine-specific install facts (what the script automates)

- CLI installs to `~/.multica/bin/multica` (Desktop runtime copy) and to
  `$(realpath $(command -v multica))` — on this machine a brew Cellar
  binary that has been overwritten with fork builds (never `brew upgrade`).
  Overwriting in place invalidates the signature and macOS SIGKILLs the copy
  (rc=137, no message); the script clears xattrs and re-signs ad-hoc after
  every copy.
- Desktop signing: default is ad-hoc, which changes the cdhash on every build
  and therefore resets macOS TCC grants (Full Disk Access, Screen Recording).
  This machine signs with `MULTICA_CODESIGN_IDENTITY="Multica Local Signing"`
  (a self-signed "Code Signing" certificate), giving a stable designated
  requirement — `identifier "ai.multica.desktop" and certificate leaf = H"…"`
  — so permissions survive rebuilds. A freshly created self-signed cert must
  be trusted first, or `codesign` reports `CSSMERR_TP_NOT_TRUSTED` and no
  identity is valid:
  `security find-certificate -c "Multica Local Signing" -p > /tmp/cert.pem &&
   security add-trusted-cert -p codeSign -r trustRoot -k ~/Library/Keychains/login.keychain-db /tmp/cert.pem`
  The identity is baked into the launchd update agent by
  `install-autoupdate.sh` (together with `MULTICA_PLATFORM`); re-run it with
  those variables set whenever the schedule is reinstalled.
  Old app is kept as `/Applications/Multica.app.bak-<version>`; delete those
  once the new build is verified — duplicate bundles with the same bundle id
  but a different cdhash are what makes macOS re-prompt or show duplicate TCC
  entries. Switching from ad-hoc to the certificate re-prompts once, because
  the app's identity changes; later updates keep the grants.
- pnpm/node live under nvm; non-interactive shells need
  `PATH="$HOME/.nvm/versions/node/<latest>/bin:$PATH"`.
- Daemons restart per profile — check for active agent tasks BEFORE
  restarting: `multica [--profile <name>] daemon logs | tail`, then
  `multica [--profile <name>] daemon restart`. Profiles live under
  `~/.multica/profiles/`.

## After the sync

- Run the script's checks (go test ./pkg/agent/ ./internal/daemon/,
  pnpm typecheck) — they must pass before installing.
- `pnpm install` is required when upstream added workspace packages
  (typecheck fails with TS2307 on fresh packages otherwise).
- The branch history is rewritten by the rebase; push with
  `git push --force-with-lease` only when the user asks.

## Cloud self-host deployment phase

The cloud server (amd64, Docker Compose behind nginx on 127.0.0.1) runs the
fork images only — the zcode runtime itself lives on the daemon host (this
Mac), so preserving it needs nothing beyond building both images from the
rebased branch. The server NEVER compiles; images are cross-built here and
shipped via `docker save | ssh docker load`.

```bash
# One deploy (build → ship → compose up -d → health check → state):
MULTICA_SSH_HOST=<alias> bash scripts/deploy-selfhost.sh [--init] [--backup] [--dry-run]

# Weekly automated loop (launchd; schedule via scripts/install-autoupdate.sh):
bash scripts/auto-update-selfhost.sh [--resume] [--force] [--no-notify]
```

Behavior an agent must know:

- `auto-update-selfhost.sh` follows **release tags**, not upstream/main tip:
  newest `v*` tag reachable from `upstream/main` vs `LAST_SYNCED_TAG`. When
  HEAD already contains the tag it skips the rebase (rebasing onto an older
  tag would rewind the branch).
- On a conflict the auto-run stops with `STATUS=NEEDS_MANUAL_SYNC` and only
  reminds afterwards. Resolve the rebase per the conventions above, then
  finish the cycle with `bash scripts/auto-update-selfhost.sh --resume`
  (re-runs sync checks with `--skip-rebase`, then builds and deploys HEAD).
- State lives in `~/.multica-fork-sync/state.env`
  (`LAST_SYNCED_TAG`, `LAST_DEPLOYED_TAG`, `PREV_DEPLOYED_TAG`, `STATUS`);
  the log is `~/.multica-fork-sync/update.log`.
- Rollback: `MULTICA_SSH_HOST=<alias> bash scripts/deploy-selfhost.sh
  --rollback` re-pins `PREV_DEPLOYED_TAG` and restarts; old images are never
  pruned on the server. Database migrations are forward-only — every deploy
  (manual and auto) now runs `--backup` first (pg_dump, keeps newest 3 in
  `<remote dir>/backups/`).

## Nightly automation (installed 2026-09-03)

The unattended loop is a **local launchd agent** — chosen over a GitHub
fork webhook because the images must be built on this Mac anyway (the server
never compiles) and no public endpoint is needed; launchd also catches up
after sleep:

- Label `com.multica.fork.autoupdate`, plist at
  `~/Library/LaunchAgents/com.multica.fork.autoupdate.plist`, runs
  `scripts/auto-update-selfhost.sh` **daily at 04:30** with baked env
  `MULTICA_SSH_HOST=portal-dev` and `MULTICA_REMOTE_DIR=/opt/multica`.
- If Docker (OrbStack/Docker Desktop) is closed the script starts it and
  waits up to 2 minutes before skipping.
- Trigger/resume/check by hand:
  `launchctl kickstart -k gui/$(id -u)/com.multica.fork.autoupdate`
  or `bash scripts/auto-update-selfhost.sh [--resume|--force]`.
- Reinstall/change schedule:
  `MULTICA_SSH_HOST=portal-dev MULTICA_REMOTE_DIR=/opt/multica bash scripts/install-autoupdate.sh --daily --hour 4 --minute 30`
  (`--uninstall` to remove; `--include-local` also rebuilds/installs local
  CLI+Desktop after deploy — off by default because it quits Multica.app and
  can interrupt agent tasks running on this Mac's runtime).
- Watch: `tail -f ~/.multica-fork-sync/update.log`; state in
  `~/.multica-fork-sync/state.env` (`STATUS` is `OK`,
  `NEEDS_MANUAL_SYNC`, or a skip reason).
- Server-side `.env` (`~/multica/.env`) pins `MULTICA_BACKEND_IMAGE` /
  `MULTICA_WEB_IMAGE` to the local tags `multica-backend` / `multica-web` and
  `MULTICA_IMAGE_TAG` to the deployed `<release>-zcode.<sha>`; business vars
  (FRONTEND_ORIGIN etc.) are edited on the server only.
