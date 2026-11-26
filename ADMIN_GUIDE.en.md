# Installing and maintaining Agent Bedolaga

The agent is a separate service Telegram bot for one selected Bedolaga installation.
Use a separate token from BotFather. Only the configured administrators have access,
and only in private chats. The service runs as root, as chosen for this project.

The local package implements the agreed Hub connection and native Bedolaga
configuration features. A Bedolaga-type Hub key is required; available actions
depend on your Hub plan and the capabilities of your installation. Local tests
do not replace live acceptance or mean an installable release has been published.

## Installation after publication by the owner

Linux with systemd running is required. On Debian/Ubuntu, the installer obtains
official Python, venv, Git and utility packages. Stable Python 3.11 or newer is
required; third-party repositories and replacement of system Python are not used.
On other Linux distributions, prepare the dependencies yourself.

After the owner publishes a release, run this in Bash as root (`curl` must be installed):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/plushkinv/Agent-Bedolaga/main/install.sh) --language en
```

Without `--language`, the installer first offers Русский / English. Use arrow keys
and Enter in a normal terminal, or 1 and 2 in a simple terminal. Russian is initially
selected; Enter confirms the selection, and q cancels. There is no automatic
selection timeout. `--language en` or `--language ru` skips this step.

The installer selects the latest stable commit on public main, prepares the
environment and asks for administrator Telegram IDs, the service bot token and
the Hub key. The token is entered without echo; separate multiple IDs with commas.
Invalid input can be corrected. You can configure the Hub key later. The installer
checks local startup; this does not confirm connectivity to Hub or Bedolaga.
It does not overwrite an existing installation. A separately downloaded script
can also be run with `bash install.sh`.

For installation without prompts, supply the token and IDs (separate multiple IDs with commas):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/plushkinv/Agent-Bedolaga/main/install.sh) install 'BOT_TOKEN' 'ADMIN_IDS' --language en < /dev/null
```

Without `--language`, a new headless installation uses Russian. Configure the Hub
key later in the bot settings. Invalid arguments stop installation before package
or file preparation. A retry after an interruption uses the saved configuration;
explicitly requesting a different language produces an error.

The agent interface, CLI and local notifications share one language. It is shown
in settings and retained across restarts, updates and recovery. There is no language
switch after installation. Existing installations remain Russian. AI replies
follow the language of your request; Hub service messages are shown as received.
The managed Bedolaga installation has independent language settings. Interface
examples in this guide use English.

Checking the service and reconfiguring it:

```bash
systemctl status bedolaga-agent.service
cd /opt/bedolaga-agent/current
venv/bin/python -m bedolaga_agent configure
systemctl restart bedolaga-agent.service
```

Empty input during configuration keeps the current value. Restart the service
after changing the token, administrator IDs or other configuration file settings.

## Configuration file

The main file is `/etc/bedolaga-agent/config.py`. It stays in place during updates;
`config.py.example` is the supplied example. Main settings:

```python
BOT_TOKEN = "separate bot token"
ADMIN_IDS = [123456789, 987654321]
TELEGRAM_API_URL = "https://api.telegram.org"
GITHUB_REPO_URL = "https://github.com/plushkinv/Agent-Bedolaga.git"
INSTALLATION_LANGUAGE = "en"
```

`INSTALLATION_LANGUAGE` accepts `ru` or `en` for the initial choice only. Once the
installation has been created, its saved language takes precedence; editing this
line does not switch it.

For Telegram, you can supply a list of addresses in the desired order. After a
network failure, subsequent calls use the next address. A send whose response was
lost is not immediately repeated. The official address is not appended implicitly.
These addresses belong to Telegram, not Hub or the managed Bedolaga installation.

`GITHUB_REPO_URL` selects the agent repository or a compatible fork, using HTTPS
or SSH and the `main` branch. Configure SSH access on the server beforehand.
After changing the address and restarting, check for updates again before installing.

Optional settings: `UPLOAD_RETENTION_DAYS = 7` controls temporary file and log
retention; `PROBE_TIMEOUT = 3` is the connection probe timeout in seconds;
`OUTPUT_BYTES = 32768` limits tool output in bytes. Other saved values survive
updates. Do not share the configuration file: it contains the token.

Older installations automatically transition from `agent.json`, retaining their
token and settings. Old files remain for compatibility and recovery. Hub keys and
connection secrets continue to be stored separately; no re-entry is required.

## Selecting Bedolaga and configuring connections

Open `/settings` in a private chat, set known search paths and select
“🔎 Discover installations”. Explicitly choose the installation you want.
The agent does not automatically select another one if the saved installation
disappears or stops.

Set “🌐 API address”. “🔑 Web API key” and “🔐 Cabinet login” are separate access
methods. Cabinet login asks for your email and password locally. Use
“🔎 Check connection” to verify the result; a successful public health check
does not by itself establish administrative access.

Enter secrets only after the dedicated prompt in settings. The bot attempts to
delete the submitted message; if deletion fails, delete it manually. Do not send
tokens or passwords as ordinary messages to the agent. `/cancel` cancels input.

Use “🔐 Configuration secret” for the secret value of a setting you want to change.
The bot saves it locally and returns a reference that you can include in a request
instead of the value. The CLI also provides `adapter-secret` with hidden input.
If the native API masks the old secret, the bot warns before replacement that it
cannot restore that value; a check after saving may only confirm that a value exists.

Ordinary settings, plans, payments, menus, content, Cabinet and notifications are
changed through available native mechanisms. Results distinguish saving, any
required activation and behavior verification. For example, a saved Telegram
menu in Cabinet mode may require a separate restart of the managed bot.
A dry run does not save settings or restart services.

Changing the managed installation preserves the application's memory on Hub.
Rebinding is available after requests finish or their status is reconciled.
Agent updates, restarts and key changes do not change this identity.

The same operations are available through the CLI:

```bash
venv/bin/python -m bedolaga_agent --help
venv/bin/python -m bedolaga_agent discover
venv/bin/python -m bedolaga_agent select <identifier-from-discover>
venv/bin/python -m bedolaga_agent connection https://example.invalid
venv/bin/python -m bedolaga_agent secret web
venv/bin/python -m bedolaga_agent login
venv/bin/python -m bedolaga_agent inspect
```

Replace the example address with your installation's address. Bedolaga errors
or unavailability should not stop the service bot.

## Updating the agent

By default, the agent checks the configured repository's main branch daily at
12:00 server time and notifies you of a stable version. Time and notification
preferences are saved within the agent; Telegram has no editors for these values.
Manual update checks remain in `/settings`. The screen shows the installed
version/commit and available candidates.

If needed, change the settings with the existing CLI:

```bash
venv/bin/python -m bedolaga_agent setting update_time 12:00
venv/bin/python -m bedolaga_agent setting notifications off
```

Use `on` to enable notifications. Changes apply without restarting.

Installation starts only after you select its button and all requests have
finished. When busy, the agent explains why it cannot proceed; it neither queues
the installation nor cancels tasks automatically. A commit subject starting with
`?` marks a beta version, which requires an explicit selection.

The selected exact commit is installed. A separate process checks the new version
and restores the previous agent and its own state if startup fails. This mechanism
neither restores nor updates the managed Bedolaga's data.

```bash
venv/bin/python -m bedolaga_agent update-check
venv/bin/python -m bedolaga_agent update-install <full-SHA>
```

For an explicitly selected beta, add `--beta`. The update check must succeed first.
Configuration and secrets live in `/etc/bedolaga-agent`; state lives in
`/var/lib/bedolaga-agent`. Do not delete these directories during an update.
By default, copies from the three latest completed updates are retained.
A preparation failure without a new copy does not displace them. Cleanup runs
at startup, daily and after update completion notifications are processed.
Unused releases and their environments are removed alongside old copies.
The active release, releases needed by retained copies and unfinished recovery
materials remain available.

If needed, change the number of copies through the CLI; for example, retain five:

```bash
venv/bin/python -m bedolaga_agent setting update_backups 5
```

The value applies at the next cleanup and survives a restart. Snapshots of
individual settings have their own retention period, seven days by default,
with saved overrides retained. They expire only for finished requests with known
outcomes. Snapshots of partial or unknown changes are retained indefinitely.
Backups stay local and are not sent to administrators or Hub. Update results
still arrive in Telegram as text. If cleanup cannot remove a file or recognize
an old release, the logs record it; check available disk space.

## If an operation is interrupted

In `/settings`, open “📋 Agent logs”. “📄 Full log” downloads only the current
part; “⚠️ Errors” downloads warnings and errors from that part. Previous parts
are not included. “📤 Send to YadrenoAdmin” switches to administration and submits
the current part for analysis of errors, causes and possible actions. A Hub key
is required; busy requests follow the normal rejection behavior without a local queue.

“🧹 Clear logs” requires confirmation. It clears local agent logs and their
temporary exports while retaining records of executed tools and unfinished
requests. New events continue to be logged. Logs show operational stages and
errors, without conversations, passwords or full tool commands.

Request formats, attachment retention and status/cancel commands are described
in the [bot guide](YAADMIN_GUIDE.en.md). An image already installed in Bedolaga
has its own lifetime and is not removed by the agent's attachment cleanup.

After a failed update, check service status and its journal. Hub/Bedolaga
unavailability does not mean the agent itself failed to start. A public release
and real Telegram connectivity require separate acceptance.
