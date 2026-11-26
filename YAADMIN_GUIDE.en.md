# Using Agent Bedolaga

Open a private chat with the service bot and send `/start`. Only administrators
specified during setup have access. The bot does not execute requests in groups.

Menus, help and local notifications use the language selected at installation:
Russian or English. It is shown in settings and retained across updates; there
is no language switch after installation. This guide uses English labels.
`/start`, `/settings` and the other commands are identical in both languages.
AI replies follow the language of your request; Hub service messages are shown
as received.

Choose a mode:

- **“🖥 Administration”** — work with the server and its environment.
- **“⚙️ Bedolaga configuration”** — work with the selected Bedolaga installation.

Administration is selected by default. The agreed connection profile is
implemented; a Bedolaga-type Hub key is required. Configuration tools are available
with suitable Hub access and support from your installation. History, the LLM and
memory belong to Hub; end-to-end operation requires separate live acceptance.

You can submit an ordinary request as text, an image, a document, a voice message
or an album. An album can contain up to ten files, each up to 10 MiB.
An accepted request retains its mode even if you subsequently select another one.

An attached image can be used to customize the selected Bedolaga installation.
Local attachments are temporary: daily cleanup normally removes them after seven
days, even if a request is unfinished. Send the file again when necessary.

The modes have separate conversations. In administration, automatic memory relates
to servers and networks; in configuration, it relates to this agent instance.
Restarts, updates, key changes and selecting another Bedolaga installation do not
create a new application identity. Rebinding preserves application memory;
conversation history and busy state remain separated by Hub key and mode.

| Command | Action |
|---|---|
| `/new` | Ask Hub to start a new conversation in the current mode |
| `/status` | Check the status and available result of a saved request |
| `/cancel` | Request cancellation; during local input, leave that input step |
| `/settings` | Select an installation, configure connections, check updates and open agent logs |
| `/help` | Open help |

If Hub is busy, requests are not placed in a local queue. A lost response does not
mean an action did not happen. `/status` checks the state without rerunning the
command. A cancellation response may only confirm receipt of the signal;
wait for completion. Cancellation does not undo changes already made.

Enter secrets only through the dedicated prompt in `/settings`. This input is
processed locally; an ordinary message is treated as a request. Installation
setup and service bot updates are covered in the [administrator guide](ADMIN_GUIDE.en.md).

Configuration supports a dry run without saving changes. After a change, distinguish
what was saved, what still needs activation and which behavior was verified.
A partial or unknown result requires checking the state before another change.
Source inspection is available in both modes; before editing source files,
the agent should warn about conflicts with updates and obtain your explicit consent.

For diagnosing the service bot itself, see [logs and interrupted operations](ADMIN_GUIDE.en.md#if-an-operation-is-interrupted).
