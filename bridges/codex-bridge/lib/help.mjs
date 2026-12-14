/**
 * The text `codex-bridge --help` prints on `platform` (default: this one). Outside Windows it is the text the
 * bridge has always printed; on Windows a note says how the socket is reached there.
 */
export function helpText(platform = process.platform) {
  const windows = platform === 'win32' ? `
On Windows the socket is reached through \`codex app-server proxy\` with the native codex.exe
(config/paths.json codex, else codex.exe on PATH).` : '';
  return `codex-bridge send THREAD TEXT [--wait | --no-wait]
codex-bridge new [--cwd DIR] [--model MODEL] [--effort EFFORT] [--name TITLE] [TEXT] [--wait | --no-wait]
codex-bridge rename THREAD --name TITLE

Use - for TEXT to read stdin. THREAD is a UUID, codex:UUID, or codex://threads/UUID.
--name TITLE        Set the thread title with new or rename
--model MODEL       Model for new thread (default: Codex config.toml)
--effort EFFORT     Reasoning effort for new thread (e.g. medium, high, xhigh)
--timeout SECONDS   Total deadline including queue time (default 1800)
--socket PATH       Unix socket (default: $CODEX_HOME/app-server-control/app-server-control.sock)
--json              Print a machine-readable receipt; errors go to stderr

Default socket connections automatically start the managed daemon if needed.${windows}
Managed threads wait for their own turn by default. Desktop queue delivery returns at enqueue.`;
}
