# Restart Resume

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/mindroom-ai/restart-resume-plugin/actions/workflows/plugin-ci.yml/badge.svg)](https://github.com/mindroom-ai/restart-resume-plugin/actions/workflows/plugin-ci.yml)
[![Docs](https://img.shields.io/badge/docs-plugins-blue)](https://docs.mindroom.chat/plugins/)
[![Hooks](https://img.shields.io/badge/docs-hooks-blue)](https://docs.mindroom.chat/hooks/)

<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="https://raw.githubusercontent.com/mindroom-ai/mindroom/main/assets/logo/logo-mark-animated.svg" />
  <img src="https://raw.githubusercontent.com/mindroom-ai/mindroom/main/assets/logo/logo-mark.svg" alt="MindRoom Logo" align="right" width="120" />
</picture>

A [MindRoom](https://github.com/mindroom-ai/mindroom) hook plugin that resumes idle threads tagged before a restart once the bot comes back online.

MindRoom already resumes active or interrupted turns natively. Use this plugin for idle threads—for example, work waiting on a config change or deploy—so the agent picks them back up automatically after the next restart:

```text
🔄 Restart completed — @mindroom_code:example.com, this thread's `pending-restart` changes are now live.
> Verify the new setting and continue the rollout.
```

- **Tag before restarting:** mark any idle thread with `pending-restart` (or `restart-pending`, or a custom tag).
- **Resumes as the verified requester:** the wake-up goes through normal MindRoom dispatch and the target's access rules still apply.
- **Targets the right agent:** set `data.agent` to a configured agent or team name or Matrix user ID. Otherwise the wake mentions the agent or team that wrote the tag, if any. A `note` is quoted on one line (up to 200 characters) and cannot add mentions.
- **Clears tags after sending:** a tag written by a managed account with no verified Matrix requester gets a non-waking notice instead. Spoofed tags are logged and left in place.

## Quick start

```bash
mindroom plugins install restart-resume-plugin
```

```yaml
plugins:
  - path: plugins/restart-resume-plugin
    # settings:
    #   tag: pending-restart  # optional; replaces both default tags
```

Update later with `mindroom plugins update restart-resume-plugin`.
Requires MindRoom plugin API **1.59** or later.

## Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `tag` | `pending-restart`, `restart-pending` | Thread tag to watch on restart. By default, `pending-restart` takes priority if both aliases have verified requesters. Setting `tag` replaces both defaults with a single stripped, lowercased tag. |

<details>
<summary><b>How it works</b></summary>

1. At service startup (`bot:ready`), `notify-after-restart` acquires a non-blocking exclusive POSIX `fcntl.flock` lock on `state_root/.restart-claim` (skipping quietly if another worker already holds it).
2. It scans joined rooms up to 3 at a time (`asyncio.TaskGroup`) for `com.mindroom.thread.tags` state events, allowing 10 seconds per room for the initial read and retrying timed-out rooms once with a 60-second read timeout—all within the hook's 5-minute (`300_000` ms) overall cap.
3. If an alias has an event at its canonical state key, that event is authoritative even if it is empty, malformed, or untrusted. Only when the canonical key is absent are other spellings considered; any `{}` tombstone then suppresses them. The old per-thread state format is ignored.
4. Each thread gets at most one message. A wake requires a managed MindRoom entity vouching for `set_by`, or a human or configured bot account vouching for itself. If MindRoom rejects a requester, the plugin tries the next eligible candidate. If none succeeds but a managed entity wrote a legacy tag, the plugin posts one non-waking notice. Untrusted tags never trigger a message or get cleared.
5. A wake clears the winning alias, other verified aliases for the same requester **and** target, and legacy managed tags. A non-waking notice clears only legacy managed tags. Before writing a `{}` tombstone, the plugin re-reads the canonical state key: changed records and separately authored canonical events are left alone. Sending and clearing run outside the discovery deadline; if clearing fails, a later restart may notify the thread again.

Notes:

- **Manifest name:** `mindroom.plugin.json` registers the plugin name as `restart-notify` (hooks-only; no agent tools required).
- **Internal parser imports:** `hooks.py` uses MindRoom's `thread_tags` parsers and record type to match its room snapshot. They are outside the stable plugin API, so `mindroom plugins check` reports them as advisories; re-run the check after MindRoom upgrades.
- **Manual install:** instead of `mindroom plugins install`, clone this repository into `plugins/restart-resume-plugin` next to your `config.yaml` and reference `path: plugins/restart-resume-plugin`.

</details>

## Hooks

| Hook | Event | Purpose |
|------|-------|---------|
| `notify-after-restart` | `bot:ready` (service) | Scan joined rooms for restart tags, send one authenticated wake-up or legacy notice per thread, and clear eligible tags |
