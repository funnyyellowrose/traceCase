/** JSONL transport only. Pi owns every model/tool decision loop. */
import { randomUUID } from 'node:crypto';
import { createWriteStream, writeSync } from 'node:fs';
import { AgentRunner, type RunnerTransport } from './agent-runner.js';
import {
  FrameDecoder, ProtocolState, encodeFrame,
  type Frame, type Scope, type StartPayload,
  type ModelResultPayload, type ToolResultPayload,
  type JevResultPayload,
} from './protocol.js';

let scope: Scope | undefined;
let runId: string | undefined;
let protocol: ProtocolState | undefined;
let sequence = 0;
let version: 1 | 2 | 3 = 1;
let runner: AgentRunner | undefined;
let terminating = false;
let output = Promise.resolve();
let pendingWrites = 0;
const pending = new Map<string, {
  kind: 'model_result' | 'tool_result' | 'jev_result';
  resolve: (value: ModelResultPayload | ToolResultPayload | JevResultPayload) => void;
  reject: (error: Error) => void;
}>();
const decoder = new FrameDecoder();
// Explicit fd I/O also works when Node classifies a supervisor's inherited handle as UNKNOWN.
const stdout = createWriteStream('', { fd: 1, autoClose: false });
const initialParent = process.ppid;
let watchdog: NodeJS.Timeout | undefined;
let forceExit: NodeJS.Timeout | undefined;

function code(error: unknown): string {
  return error instanceof Error && /^[A-Z][A-Z0-9_:.-]{0,160}$/.test(error.message)
    ? error.message : 'WORKER_INTERNAL_ERROR';
}

function send(kind: Frame['kind'], payload: unknown): Promise<void> {
  if (!scope || !runId) return Promise.reject(new Error('WORKER_NOT_STARTED'));
  if (++pendingWrites > 128) return Promise.reject(new Error('WORKER_OUTPUT_BACKPRESSURE_LIMIT'));
  const frame = { version, run_id: runId, seq: ++sequence, scope, kind, payload } as Frame;
  output = output.then(async () => {
    protocol?.accept(frame, 'worker');
    const bytes = encodeFrame(frame);
    await new Promise<void>((resolve, reject) => {
      stdout.write(bytes, error => error ? reject(error) : resolve());
    });
  }).finally(() => { pendingWrites -= 1; });
  return output;
}

function rejectPending(reason: string): void {
  for (const value of pending.values()) value.reject(new Error(reason));
  pending.clear();
}

function stop(reason: string): void {
  if (terminating) return;
  runner?.cancel(reason);
  rejectPending(reason);
  if (!runner) {
    writeSync(2, `${reason}\n`);
    process.exit(1);
  }
  forceExit ??= setTimeout(() => process.exit(1), 3000);
  forceExit.unref();
}

const transport: RunnerTransport = {
  emit: async (name, counters) => {
    await send('event', { name, counters });
  },
  request: async (kind, payload, signal) => {
    if (signal.aborted) throw new Error('WORKER_CANCELLED');
    const requestId = randomUUID();
    const responseKind = kind === 'model_request' ? 'model_result' : kind === 'jev_request' ? 'jev_result' : 'tool_result';
    return await new Promise<ModelResultPayload | ToolResultPayload | JevResultPayload>((resolve, reject) => {
      const abort = () => {
        pending.delete(requestId);
        reject(new Error('WORKER_CANCELLED'));
      };
      signal.addEventListener('abort', abort, { once: true });
      pending.set(requestId, {
        kind: responseKind,
        resolve: value => { signal.removeEventListener('abort', abort); resolve(value); },
        reject: error => { signal.removeEventListener('abort', abort); reject(error); },
      });
      void send(kind, { ...payload, request_id: requestId }).catch(error => {
        pending.delete(requestId);
        signal.removeEventListener('abort', abort);
        reject(error);
        stop('WORKER_OUTPUT_FAILED');
      });
    });
  },
};

async function start(payload: StartPayload): Promise<void> {
  try {
    runner = new AgentRunner(payload, transport);
    watchdog = setInterval(() => {
      if (process.ppid !== initialParent || process.ppid === 1) stop('PARENT_PROCESS_LOST');
    }, 250);
    watchdog.unref();
    const result = await runner.run();
    await send('finished', result);
    terminating = true;
    if (watchdog) clearInterval(watchdog);
    if (forceExit) clearTimeout(forceExit);
    rejectPending('WORKER_FINISHED');
    process.stdin.pause();
    await output;
    process.exit(0);
  } catch (error) {
    terminating = true;
    rejectPending('WORKER_FAILED');
    writeSync(2, `${code(error)}\n`);
    try {
      await send('error', { code: code(error), retryable: false, outcome: 'unknown' });
      await output;
    } catch { /* stdout loss cannot be recovered by claiming completion. */ }
    process.exit(1);
  }
}

function accept(frame: Frame): void {
  if (terminating) throw new Error('WORKER_ALREADY_FINISHED');
  if (!protocol) {
    if (frame.kind !== 'start') throw new Error('FIRST_FRAME_MUST_BE_START');
    scope = frame.scope;
    version = frame.version;
    runId = frame.run_id;
    protocol = new ProtocolState(scope, runId);
    protocol.accept(frame, 'host');
    void start(frame.payload as StartPayload);
    return;
  }
  protocol.accept(frame, 'host');
  if (frame.kind === 'cancel') {
    stop('HOST_CANCELLED');
    return;
  }
  if (frame.kind !== 'model_result' && frame.kind !== 'tool_result' && frame.kind !== 'jev_result') {
    throw new Error('UNEXPECTED_HOST_FRAME');
  }
  const result = frame.payload as ModelResultPayload | ToolResultPayload | JevResultPayload;
  const request = pending.get(result.request_id);
  if (!request || request.kind !== frame.kind) throw new Error('UNEXPECTED_OR_DUPLICATE_RESPONSE');
  pending.delete(result.request_id);
  request.resolve(result);
}

process.stdin.on('data', (chunk: Buffer) => {
  try {
    for (const frame of decoder.feed(chunk)) accept(frame);
  } catch (error) {
    stop(code(error));
  }
});
process.stdin.on('end', () => {
  try { decoder.finish(); } catch (error) { stop(code(error)); return; }
  if (!terminating) stop('PARENT_INPUT_CLOSED');
});
process.stdin.on('error', () => stop('PARENT_INPUT_FAILED'));
stdout.on('error', () => stop('WORKER_OUTPUT_FAILED'));
process.on('SIGTERM', () => stop('PROCESS_TERMINATED'));
process.on('SIGINT', () => stop('PROCESS_INTERRUPTED'));
