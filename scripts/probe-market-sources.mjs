import { spawn } from 'node:child_process';
import { resolve } from 'node:path';

const root = resolve(import.meta.dirname, '..');
// Forward both the historical CLI and --boards/--board-timeout unchanged.
// Board requests enforce their own process-level deadlines in the Python CLI.
const child = spawn(resolve(root, '.venv/bin/python'), ['-m', 'backend.probe_sources', ...process.argv.slice(2)], {
  cwd: root, stdio: 'inherit', env: process.env,
});
child.on('error', () => { process.stderr.write('无法启动行情检查，请先运行 npm run setup\n'); process.exitCode = 1; });
child.on('exit', (code, signal) => { process.exitCode = code ?? (signal ? 1 : 1); });
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    if (child.exitCode === null && child.signalCode === null) child.kill(signal);
  });
}
