/**
 * The text `dsh-bridge --help` prints on `platform` (default: this one). Outside Windows it is the text the
 * bridge has always printed; on Windows `--socket` names a pipe.
 */
export function helpText(platform = process.platform) {
  const socket = platform === 'win32'
    ? `--socket PATH       Named pipe (default: $DSH_BRIDGE_SOCKET or \\\\.\\pipe\\dsh-bridge-<user>; with several
                    DSH hosts running, the one that has the session, else the desktop app)`
    : `--socket PATH       Unix socket (default: $DSH_BRIDGE_SOCKET or $DSH_HOME/dsh-bridge/dsh-bridge.sock; with
                    several DSH hosts running, the one that has the session, else the desktop app)`;
  return `dsh-bridge send SESSION TEXT [--wait | --no-wait] [--request-id ID]
dsh-bridge new [--cwd DIR] [--preset PRESET] [--model MODEL] [--effort EFFORT] [--title TITLE] [TEXT] [--wait | --no-wait]
dsh-bridge status SESSION
dsh-bridge turn SESSION REQUEST_ID
dsh-bridge queue SESSION
dsh-bridge queue-update SESSION REQUEST_ID TEXT
dsh-bridge queue-delete SESSION REQUEST_ID
dsh-bridge health

Use - for TEXT to read stdin. SESSION is session-UUID, dsh:session-UUID, dsh:UUID, or bare UUID.
--cwd DIR           Working directory for new session (auto-attaches matching Workspace)
--preset PRESET     Agent preset for new session (default: DSH host default)
--model MODEL       Model for new session (model or provider/model)
--effort EFFORT     Reasoning effort for new session (e.g. medium, high)
--title TITLE       Title for new session (default for empty new: 'DSH bridge')
--request-id ID     Explicit idempotency key for queued prompt delivery
--timeout SECONDS   Total deadline including queue time (default 1800)
${socket}
--json              Print a machine-readable receipt; errors go to stderr

turn is read-only: reports how the turn that took in REQUEST_ID ended (completed, aborted, error, ..., running, absent, or unknown when the session is not loaded).
queue lists the prompts this bridge queued that still wait (requestId, text, editable), or queue=null when the host cannot say. queue-update replaces the text of one and queue-delete removes one, by REQUEST_ID; each reports updated or deleted false when the entry is gone or not ours. They never touch a running turn.
Prompts are always queued at turn boundaries (never steer). Waits for turn completion by default.`;
}
