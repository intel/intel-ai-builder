# Migration guide: superclaw-ctl 2.0.0

This guide covers upgrading an existing `superclaw-ctl` installation to
version 2.0.0, released with SuperClaw v2.0. For a new installation, follow
the setup steps in [USER-GUIDE.md](USER-GUIDE.md).

## What changes in 2.0.0

- The edge server now serves **Qwen3.8-Flash-Next** instead of
  Qwen3-Coder-Next. The new model is about 181 GB; allow about 185 GB of free
  disk space.
- Prebuilt binaries are no longer published; build `superclaw-ctl` from the
  source code.

The upgrade keeps the existing configuration and API key, so the Client App
keeps the same URL and connection key.

## Recommended upgrade

Run the following commands on the model-serving workstation.

1. Stop the serving stack with your current `superclaw-ctl`:

   ```bash
   superclaw-ctl down
   ```

2. Build and install `superclaw-ctl` 2.0.0 from the source code:

   ```bash
   git clone --branch dev https://github.com/intel/intel-ai-builder.git
   cd intel-ai-builder/superclaw/superclaw-ctl
   bash packaging/build.sh
   sudo install -m 0755 dist/superclaw-ctl /usr/local/bin/superclaw-ctl
   superclaw-ctl version
   ```

   If `uv` is not installed yet, see
   [Install `superclaw-ctl`](USER-GUIDE.md#install-superclaw-ctl).

3. Upgrade, download the new model, and start the server:

   ```bash
   superclaw-ctl upgrade
   superclaw-ctl models download
   superclaw-ctl up
   superclaw-ctl status
   ```

`upgrade` refreshes the compose file, chat template, and vLLM image, renames
any legacy model directories, and keeps the existing API key. It is safe to
run again.

If there is not enough disk space, `models download` offers to delete the old
Qwen3-Coder-Next model after you confirm.

The first start of the new model can take a long time. Follow progress with
`superclaw-ctl logs -f`.

## Important: do not re-run `init`

Do not run `superclaw-ctl init` to apply an upgrade. `init` generates a new
`VLLM_API_KEY` and can invalidate existing clients, browser sessions, and saved
environment files.

Run `init` only for a genuinely new installation. If an existing installation
does not have its configuration, restore or locate the original
`~/.config/superclaw-ctl/` directory before upgrading.

## Compose files and `--force`

`upgrade` refuses to overwrite a compose file that appears to have been
hand-modified. It also refuses to continue while containers are running.

If the compose file is intentionally customized:

1. Stop the containers with `superclaw-ctl down`.
2. Review the differences and make a backup of any custom configuration.
3. Run `superclaw-ctl upgrade --force` only if replacing the managed compose
   file is acceptable.

When `--force` replaces a managed compose file, it keeps the previous file as
`<file>.bak`. The base compose file is managed by `superclaw-ctl`; files listed
in `config.compose.extra_files` are not rewritten automatically.

If an extra compose file contains a legacy model path, update it manually to
the canonical directory name before starting the stack.

## Model directory names (from releases before 1.2.0)

Since 1.2.0, model directories use owner-scoped names derived from their
Hugging Face repository IDs. `upgrade` renames these for you:

| Model | Legacy directory | Canonical directory |
|---|---|---|
| Qwen3-Coder-Next | `Qwen3-Coder-Next` | `Qwen--Qwen3-Coder-Next` |
| KaLM embedding v2.5 | `KaLM-embedding-v2.5` | `KaLM-Embedding--KaLM-embedding-multilingual-mini-instruct-v2.5` |

### Manual layout migration

Use this only when you need to inspect or control the directory migration
separately from the compose refresh:

```bash
# Preview changes; this does not rename anything.
superclaw-ctl models migrate-layout

# Apply all planned renames.
superclaw-ctl models migrate-layout --apply

# Apply a single model migration.
superclaw-ctl models migrate-layout \
  --model KaLM-Embedding/KaLM-embedding-multilingual-mini-instruct-v2.5 --apply
```

If both a legacy and canonical directory exist, the command stops rather than
choosing which one to keep. Resolve the duplicate manually after checking
which directory contains the complete model, then retry the migration.

## Troubleshooting

- **Containers are running:** run `superclaw-ctl down` and retry.
- **No configuration found:** do not initialize over an existing installation;
  restore `~/.config/superclaw-ctl/` first.
- **A legacy directory is still referenced:** run `superclaw-ctl upgrade` and
  update any `config.compose.extra_files` entries manually.
- **A canonical model directory is missing:** run
  `superclaw-ctl models download --model <owner>/<model> --verify`, then
  download or repair the model if verification reports missing files.
- **A custom router port is used:** pass the same `--router-port` value to
  `superclaw-ctl status` that was used with `up`.
