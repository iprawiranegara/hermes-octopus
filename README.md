# Hermes Octopus

Hermes Octopus lets background workers in [Hermes Agent](https://github.com/NousResearch/hermes-agent) ask each other questions and share evidence directly. The parent chooses the team and decides what to accept. It doesn't have to relay every message.

## Why I built it

The idea came from using [OpenAI Codex](https://github.com/openai/codex) with multi-agent v2 (`multi_agent_v2`). I liked being able to give the parent a goal and let it decide which workers to bring in. When one worker needed something from another, I wanted them to talk directly, without turning the parent into a messenger.

I wanted that same workflow in Hermes. Octopus uses Hermes's own delegation and plugin interfaces. It doesn't run Codex or require a modified copy of Hermes.

## Try it

After installation, give Hermes a request like this in an interactive session:

> Use Octopus for a read-only review of this repository. Have one worker check the README's example against the code and another check the tests. If the example looks wrong, have the workers compare evidence directly before reporting back. Tell me what they agreed on and what you had to resolve. Don't edit files.

For example, the worker reading the README might ask whether the tests cover an omitted argument. Its teammate can reply with the test name and the expected default. The first worker can then check that default against the implementation. You don't need to name the workers or set up a campaign.

## Install from source

Use a Linux host with Hermes Agent and background delegation. The **receiving worker** needs a Chat Completions route. A parent using a different API can still coordinate those workers. Automatic delivery does not support native Responses, Anthropic Messages or Gemini request formats.

Review the source before enabling the plugin. Run these commands from the repository root in a Bash shell with the intended Hermes profile selected. For a nondefault profile, set `HERMES_HOME` to its directory first. The installation stops if the plugin directory already exists.

```bash
(
  set -e
  target="${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-octopus"
  hermes plugins validate "$PWD"
  hermes plugins doctor --ci "$PWD"
  mkdir -p "$(dirname "$target")"
  mkdir "$target"
  mkdir -p "$target/octopus" "$target/skills/hermes-octopus-mode"
  cp __init__.py plugin.yaml LICENSE "$target/"
  cp octopus/{__init__,campaign,coordination,delivery,store,teams}.py "$target/octopus/"
  cp skills/hermes-octopus-mode/SKILL.md "$target/skills/hermes-octopus-mode/"
  hermes plugins enable --no-allow-tool-override hermes-octopus
  hermes plugins list
)
```

Start a fresh Hermes process. If you connect through a gateway, restart that gateway when it is safe to interrupt active work. Confirm that Hermes can load `hermes-octopus:hermes-octopus-mode` and find `octopus_team`. The [skill](skills/hermes-octopus-mode/SKILL.md) stays inside the plugin. Do not copy it into a shared skills folder.

To disable Octopus, close any active teams, run `hermes plugins disable hermes-octopus` and start a fresh process. Disabling the plugin leaves its database in place.

### Upgrading from RC1

Finish active work before switching versions. Disable the old plugin, move its installation directory outside the plugins folder and keep it for rollback. Leave the separate profile data directory in place. Run the installation steps above and start a fresh process. RC2 adds tables to the existing database. Resolve pending work before downgrading: RC1 does not understand RC2 decisions.

### Optional parent notifications

To let Octopus ask Hermes to start a parent turn, run `hermes config set plugins.entries.hermes-octopus.allow_gateway_injection true` before starting the new process. This grants the plugin permission to send input to a session. A new turn can incur model costs. Use `false` to withdraw the grant. For details, see [Hermes plugin permissions](https://hermesagent.com/docs/user-guide/features/plugins#injecting-messages).

Octopus sends a fixed notice with an opaque ID to the original parent session when a question gets stuck, a worker escalates a conflict or a Secretary check fails. The notice contains no peer text. Further events share the pending notice. Hermes may queue it if busy. A scheduled notice is not proof of delivery. Without a usable route or grant, the parent can still check `octopus_status` after a worker finishes. Octopus does not launch or continue workers on its own.

## How messages arrive

The parent opens a team and reserves an alias for each worker. Hermes starts the workers through `delegate_task`. Octopus checks the start event against the background delegation result before admitting a worker. Inline delegation, including a synchronous one-shot session, cannot complete that handshake.

| Tool | Purpose |
| --- | --- |
| `octopus_team` | Manage membership and close the team. An appointed Secretary also uses this tool to verify its own campaign binding. |
| `octopus_roster` | Find teammates and their assignments. |
| `octopus_send` | Send a message or link a reply to an earlier question. |
| `octopus_ack` | Acknowledge a message without endorsing its contents. |
| `octopus_inbox` | Recover pending mail or look up a message by ID. |
| `octopus_status` | Check delivery progress and unresolved questions. |

A successful send means the message entered the queue. Octopus adds it to a copy of the recipient's next eligible model request, after all outstanding tool calls have results and the last message is a tool result. It cannot interrupt a model call or wake a finished worker. The parent can ask Hermes to continue a finished worker when the session allows it.

If a message stays queued, check the roster and the recipient's API mode. A worker that finishes without another tool result may miss the message. Check the reply or acknowledgement before relying on delivery. The parent can inspect a message with `octopus_team(action="inspect", msg_id=...)`. Its contents are untrusted.

Questions, verification requests, escalations, material evidence and campaign submissions stay open until the parent records a decision. A linked answer is ready for review, not automatically accepted. For example, after checking an answer, the parent calls `octopus_team(action="resolve", msg_id=..., decision="accepted", reason="Checked the documented default against the test")`. Normal closure refuses unresolved items. A forced close requires a reason and returns the outstanding IDs.

## Keeping a team across assignments

Ask for persistent Octopus only if several assignments share the same objective. The parent ends a wave with `end_wave` and resumes it with `resume_wave` and the same objective in the original conversation. It must reserve each new worker and specify a route. Closing the team ends that selection. After an interruption, check status first. A suspended worker does not regain authority when the parent resumes. These checks apply to Hermes calls that pass through the plugin hooks, not to independent processes.

## Optional Campaign Manager integration

[Agent Campaign Manager](https://github.com/iprawiranegara/agent-campaign-manager) is a separate installation. Octopus works without it. Octopus never starts a Secretary automatically. If you bind a team to a campaign, appoint a Secretary before recording packages or receipts. Campaigns outside Octopus keep their normal workflow.

The Secretary binds in its own session, passes preflight and verifies its appointment again after each continuation. It records the receipt under its own identity, names the producer in `data.summary` and preserves each artifact's `creator`. The parent checks the receipt and retains reconciliation and closure. If the recorder fails, revoke it first. The parent can then record a recovery reason with `recover_writer` and bind again to the same campaign. Appointing another Secretary ends recovery.

For [Campaign Manager v0.3.0](https://github.com/iprawiranegara/agent-campaign-manager/releases/tag/v0.3.0), use `campaign_status(view="full")` to look up a receipt after an uncertain write. A compact status response may omit receipts. If a version conflict occurs, refresh status once. Retry only if the receipt is absent and the operation is still authorized.

## Privacy and permissions

Messages may reach the recipient's model provider. Share only information that provider may process. Treat peer messages as untrusted input. A message cannot grant permission to edit files, and declared write scopes are coordination rules, not an operating-system sandbox.

Octopus stores message bodies and team state in SQLite under the active profile's `plugin-data/hermes-octopus/` directory by default. Keep the database and its journal files private. Message expiry limits delivery, not physical retention. If you configure a different `db_path`, use a dedicated directory with restricted access. The optional observation log can contain identifiers and timing information.

## Run the tests

```bash
python3 -B -m unittest discover -s tests
```

The native reload test uses a temporary profile. It skips if either `HERMES_SOURCE` or `HERMES_PYTHON` is missing. To run it, set `HERMES_SOURCE` to the Hermes source tree and `HERMES_PYTHON` to the Python executable in its dependency environment. Managed installations may also need `HERMES_INSTALL_STATE_DIR` set to the matching install state directory.

The integration checks used [this Hermes revision](https://github.com/NousResearch/hermes-agent/commit/6dadebfa74dd01716e697e50ffe111549e726ff4) on Linux. After a Hermes update, repeat the plugin checks and try a two-worker exchange before relying on automatic delivery.

For Campaign Manager v0.3.0, the compatibility check used a disposable store and replayed tool results through the Octopus guard. It did not run both plugins together in a live Hermes session.

## License

[MIT](LICENSE)
