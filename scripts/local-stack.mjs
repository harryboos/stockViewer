import { existsSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { spawn } from 'node:child_process';

const root = resolve(import.meta.dirname, '..');
const mode = process.argv[2] === 'start' ? 'start' : 'dev';
const python = join(root, '.venv', 'bin', 'python');
const vinext = join(root, 'node_modules', '.bin', 'vinext');

if (!existsSync(python)) {
  process.stderr.write('尚未安装本地数据服务，请先运行 npm run setup\n');
  process.exit(1);
}

const backendPort = process.env.STOCK_BACKEND_PORT || '8000';
const stackEnv = { ...process.env, STOCK_BACKEND_URL: process.env.STOCK_BACKEND_URL?.trim() || `http://127.0.0.1:${backendPort}` };
const backend = spawn(
  python,
  ['-m', 'uvicorn', 'backend.main:app', '--host', '127.0.0.1', '--port', backendPort],
  { cwd: root, stdio: 'inherit', env: { ...process.env, PYTHONUNBUFFERED: '1' } },
);
const frontend = spawn(vinext, [mode], { cwd: root, stdio: 'inherit', env: stackEnv });
const children = [backend, frontend];
let stopping = false;
let forceTimer = null;

function isRunning(child) {
  return child.exitCode === null && child.signalCode === null;
}

function killChildren(signal) {
  for (const child of children) {
    if (isRunning(child)) child.kill(signal);
  }
}

function stop(signal = 'SIGTERM') {
  if (stopping) {
    killChildren('SIGKILL');
    return;
  }
  stopping = true;
  killChildren(signal);
  forceTimer = setTimeout(() => killChildren('SIGKILL'), 10_000);
  forceTimer.unref();
}

for (const child of children) {
  child.on('error', (error) => {
    process.stderr.write(`启动失败：${error.message}\n`);
    process.exitCode = 1;
    stop();
  });
  child.on('exit', (code, signal) => {
    if (!stopping) {
      stop();
      // Unexpected exit of either service must return non-zero even if exit code was 0.
      process.exitCode = code || 1;
    } else if (children.every((item) => !isRunning(item)) && forceTimer) {
      clearTimeout(forceTimer);
      forceTimer = null;
    }
    void signal;
  });
}
process.on('SIGINT', () => stop('SIGTERM'));
process.on('SIGTERM', () => stop('SIGTERM'));
