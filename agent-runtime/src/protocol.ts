/** PM02 wire contract. JSON Schema is generated from app/pi_jev_protocol.py. */
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { Ajv2020 } from "ajv/dist/2020.js";

export const VERSION = 3;
export const MAX_FRAME = 2 * 1024 * 1024;
export const MAX_SAFE_INTEGER = Number.MAX_SAFE_INTEGER;
export const SCHEMA_ID = "urn:testpilot:pi-jev:protocol:v3";
export const OPERATION_TOOLS = ["observe", "click", "fill", "select", "wait", "attempt", "done"] as const;
export const HOST_KINDS = new Set(["start", "cancel", "model_result", "tool_result", "jev_result"]);
export const WORKER_KINDS = new Set(["model_request", "tool_request", "jev_request", "event", "finished", "error"]);
export type Purpose = "operation" | "analysis" | "protocol_probe";
export type DecisionMode = 'pi_only' | 'pi_jev';
export type ToolName = typeof OPERATION_TOOLS[number] | "probe.read";
export type Scope = {profile: "workflow_operation"; project_id: number; workflow_id: string;
  stage_id: string; attempt: number; owner: string; contract_sha256: string; runtime_sha256: string}
  | {profile: "fault_analysis"; project_id: number; result_id: number; version: 1 | 2;
  expected_revision: number; request_id: string; evidence_sha256: string; runtime_sha256: string};
export interface ModelIdentity {provider: string; model: string; api: string; configuration_sha256: string}
export interface Counters {model_calls: number; jev_calls: number; used_tokens: number;
  reserved_tokens: number; steps: number; iterations: number; repeats: number; unchanged: number}
export interface Limits {max_calls: number; max_tokens: number; max_steps: number; max_iterations: number;
  max_output_tokens: number; max_jev_calls: number; deadline_ms: number}
export interface ToolArguments {selector?: string | null; value?: string | null;
  action_id?: string | null; timeout_ms?: number | null}
export interface TextBlock {type: "text"; text: string}
export interface ToolCall {type: "toolCall"; id: string; name: string; arguments: ToolArguments}
export type Content = TextBlock | ToolCall;
export interface NativeMessage {role: "user" | "assistant" | "toolResult"; content: Content[];
  tool_call_id?: string | null; tool_name?: string | null; is_error?: boolean | null}
export interface ToolDefinition {name: ToolName; description: string; parameters: Record<string, unknown>}
export interface RequestSnapshot {model: ModelIdentity; system_prompt: string; messages: NativeMessage[];
  tools: ToolDefinition[]; max_output_tokens: number}
export interface StartPayload {purpose: Purpose; model: ModelIdentity; prompt: string; tools: ToolName[];
  limits: Limits; counters: Counters; approved_action_ids: string[]; observation_sha256: string;
  previous_candidate_sha256: string | null; resume_messages?: NativeMessage[];
  jev?: {model: ModelIdentity; policy_version: 'tool_task_fit_v1'; confidence_milli: number;
    probability_milli: number; max_output_tokens: number} | null;
  decision_mode?: DecisionMode | null}
export interface Usage {input_tokens: number | null; output_tokens: number | null; total_tokens: number | null}
export interface ModelRequestPayload {request_id: string; request: RequestSnapshot; snapshot_sha256: string}
export interface ModelResultPayload {request_id: string; model: ModelIdentity; content: Content[];
  stop_reason: "stop" | "tool_use" | "error" | "aborted"; usage: Usage; error_code?: string | null}
export interface ToolRequestPayload {request_id: string; tool_call_id: string; tool: ToolName;
  arguments: ToolArguments; observation_sha256: string; candidate_sha256: string}
export interface ToolResultPayload {request_id: string; tool_call_id: string; tool: ToolName;
  is_error: boolean; text: string; observation_sha256: string; all_actions_observed: boolean; step_admitted: boolean}
export interface JevRequestPayload {request_id: string; question_version: "tool_task_fit_v1"; model: ModelIdentity;
  candidate_sha256: string; observation_sha256: string; task_intent: string;
  candidate: {tool: ToolName; arguments: ToolArguments}}
export interface JevResultPayload {request_id: string; question_version: "tool_task_fit_v1"; model: ModelIdentity;
  candidate_sha256: string; observation_sha256: string; decision: "matches" | "mismatches" | "unknown";
  confidence: number | null; probability: number | null; status: "ok" | "degraded";
  degraded_reason: string | null; usage: Usage;
  call_state?: 'not_sent' | 'settled' | 'unknown' | null; reserved_tokens?: number | null}
export interface EventPayload {name: string; detail?: string; counters?: Counters | null}
export interface FinishedPayload {status: "completed" | "cancelled" | "limit_reached" | "failed";
  reason: string; counters: Counters; all_actions_observed: boolean; business_verdict: "not_evaluated"}
export interface ErrorPayload {code: string; message?: string; retryable: boolean;
  outcome: "not_sent" | "unknown" | "rejected"; request_id?: string | null}
export interface Payloads {start: StartPayload; cancel: {reason: string}; model_request: ModelRequestPayload;
  model_result: ModelResultPayload; tool_request: ToolRequestPayload; tool_result: ToolResultPayload;
  jev_request: JevRequestPayload; jev_result: JevResultPayload; event: EventPayload;
  finished: FinishedPayload; error: ErrorPayload}
export type FrameKind = keyof Payloads;
export type FrameOf<K extends FrameKind> = {version: 1 | 2 | 3; run_id: string; seq: number; scope: Scope; kind: K; payload: Payloads[K]};
export type Frame = {[K in FrameKind]: FrameOf<K>}[FrameKind];
export interface Checkpoint {version: 1; purpose: Purpose; run_id: string; scope: Scope; input_sha256: string;
  last_host_seq: number; last_worker_seq: number; messages: NativeMessage[]; counters: Counters;
  observation_sha256: string; previous_candidate_sha256: string | null; call_refs: string[];
  tool_refs: string[]; action_refs: string[]; pending_requests: string[]; reason: string; complete: boolean}

export class ProtocolError extends Error {constructor(code: string) {super(code); this.name = "ProtocolError";}}
function requireThat(condition: unknown, code: string): asserts condition {
  if (!condition) throw new ProtocolError(code);
}

const schema = JSON.parse(readFileSync(new URL("../../protocol/schema.json", import.meta.url), "utf8"));
const ajv = new Ajv2020({strict: false, allErrors: false, validateFormats: false, coerceTypes: false, useDefaults: false});
ajv.addSchema(schema);
const frameSchema = ajv.getSchema(SCHEMA_ID)!;
const checkpointSchema = ajv.getSchema(`${SCHEMA_ID}#/$defs/Checkpoint`)!;

function validUnicode(text: string): boolean {
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = text.charCodeAt(++i);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return false;
    } else if (code >= 0xdc00 && code <= 0xdfff) return false;
  }
  return true;
}

function normalize(value: unknown, fractional = false, path = "", depth = 0): any {
  requireThat(depth <= 40, "PROTOCOL_NESTING_LIMIT");
  if (value === null || typeof value === "boolean") return value;
  if (typeof value === "string") {
    requireThat(validUnicode(value), "PROTOCOL_UTF8_INVALID");
    return value;
  }
  if (typeof value === "number") {
    requireThat(Number.isFinite(value) && Math.abs(value) <= MAX_SAFE_INTEGER, "PROTOCOL_NUMBER_INVALID");
    requireThat(Number.isInteger(value) || fractional && ["payload.confidence", "payload.probability"].includes(path),
      "PROTOCOL_INTEGER_REQUIRED");
    return Object.is(value, -0) ? 0 : value;
  }
  if (Array.isArray(value)) return value.map((item, i) => normalize(item, fractional, `${path}.${i}`, depth + 1));
  requireThat(typeof value === "object" && value !== null
    && [Object.prototype, null].includes(Object.getPrototypeOf(value)), "PROTOCOL_JSON_TYPE_INVALID");
  const out: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(value)) {
    requireThat(validUnicode(key), "PROTOCOL_UTF8_INVALID");
    Object.defineProperty(out, key, {value: normalize(item, fractional, path ? `${path}.${key}` : key, depth + 1),
      writable: true, configurable: true, enumerable: true});
  }
  return out;
}

export function canonicalJson(value: unknown): string {
  const normalized = normalize(value);
  function encode(item: any): string {
    if (Array.isArray(item)) return `[${item.map(encode).join(",")}]`;
    if (item !== null && typeof item === "object") {
      return `{${Object.keys(item).sort().map(key => `${JSON.stringify(key)}:${encode(item[key])}`).join(",")}}`;
    }
    return JSON.stringify(item);
  }
  return encode(normalized);
}
export function digest(value: unknown): string {return createHash("sha256").update(canonicalJson(value), "utf8").digest("hex");}

function profile(scope: Scope, purpose: Purpose): void {
  requireThat(scope.profile === (purpose === "analysis" ? "fault_analysis" : "workflow_operation"),
    "PROTOCOL_PURPOSE_SCOPE_MISMATCH");
}
function messages(items: NativeMessage[], requireComplete = true): void {
  const pending = new Map<string, string>(), seen = new Set<string>();
  for (const message of items) {
    const calls = message.content.filter((v): v is ToolCall => v.type === "toolCall");
    requireThat(message.role === "assistant" || !calls.length, "PROTOCOL_TOOL_CALL_ROLE");
    requireThat(calls.length <= 1, "PROTOCOL_MULTIPLE_TOOLS");
    if (message.role === "toolResult") {
      requireThat(typeof message.tool_call_id === "string" && pending.has(message.tool_call_id)
        && pending.get(message.tool_call_id) === message.tool_name && typeof message.is_error === "boolean",
      "PROTOCOL_TOOL_RESULT_UNPAIRED");
      pending.delete(message.tool_call_id);
    } else {
      requireThat(!pending.size, "PROTOCOL_TOOL_RESULT_MISSING");
      requireThat([message.tool_call_id, message.tool_name, message.is_error].every(v => v == null),
        "PROTOCOL_TOOL_RESULT_FIELDS");
    }
    for (const call of calls) {
      requireThat(!seen.has(call.id), "PROTOCOL_TOOL_CALL_DUPLICATE");
      pending.set(call.id, call.name); seen.add(call.id);
    }
  }
  if (requireComplete) requireThat(!pending.size, "PROTOCOL_TOOL_RESULT_MISSING");
}
function candidate(tool: ToolName, args: ToolArguments): void {
  // Match Python str.strip() exactly; JS trim differs on U+0085 and U+FEFF.
  const whitespaceOnly = /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/u;
  if (["click", "fill", "select", "wait"].includes(tool)) requireThat(typeof args.selector === "string"
    && !whitespaceOnly.test(args.selector), "PROTOCOL_SELECTOR_REQUIRED");
  if (["fill", "select"].includes(tool)) requireThat(typeof args.value === "string", "PROTOCOL_VALUE_REQUIRED");
  if (tool === "attempt") requireThat(args.action_id, "PROTOCOL_ACTION_REQUIRED");
  if (tool === "probe.read") requireThat(!Object.keys(args).length, "PROTOCOL_PROBE_ARGUMENTS");
}
function usage(value: Usage): void {
  if (value.input_tokens !== null && value.output_tokens !== null && value.total_tokens !== null)
    requireThat(value.input_tokens + value.output_tokens === value.total_tokens, "PROTOCOL_USAGE_MISMATCH");
}

export function validateFrame(value: unknown): Frame {
  const data = normalize(value, typeof value === "object" && value !== null && (value as any).kind === "jev_result");
  requireThat(frameSchema(data), "PROTOCOL_SCHEMA_INVALID");
  const frame = data as Frame;
  switch (frame.kind) {
    case "start": {
      const p = frame.payload; profile(frame.scope, p.purpose); messages(p.resume_messages ?? []);
      requireThat(frame.version >= 2 || !('jev' in p), 'PROTOCOL_VERSION_FEATURE_INVALID');
      requireThat(frame.version === 1 || 'jev' in p, 'PROTOCOL_V2_CONFIGURATION_REQUIRED');
      requireThat(frame.version !== 2 || p.purpose !== 'operation' || p.jev != null, 'PROTOCOL_JEV_CONFIGURATION_REQUIRED');
      if (frame.version === 3) {
        requireThat(p.decision_mode === 'pi_only' || p.decision_mode === 'pi_jev', 'PROTOCOL_DECISION_MODE_REQUIRED');
        requireThat((p.decision_mode === 'pi_only') === (p.jev === null), 'PROTOCOL_DECISION_MODE_JEV_MISMATCH');
      } else requireThat(!('decision_mode' in p), 'PROTOCOL_VERSION_FEATURE_INVALID');
      requireThat(p.jev == null || ['operation', 'protocol_probe'].includes(p.purpose), 'PROTOCOL_JEV_SCOPE_INVALID');
      const allowed = p.purpose === "operation" ? new Set<string>(OPERATION_TOOLS) : new Set(p.purpose === "protocol_probe" ? ["probe.read"] : []);
      requireThat(new Set(p.tools).size === p.tools.length && p.tools.every(t => allowed.has(t)), "PROTOCOL_TOOL_SCOPE_INVALID");
      requireThat(new Set(p.approved_action_ids).size === p.approved_action_ids.length, "PROTOCOL_ACTION_DUPLICATE");
      requireThat(p.purpose === "operation" || !p.approved_action_ids.length, "PROTOCOL_ACTION_SCOPE_INVALID");
      const c = p.counters, l = p.limits;
      requireThat(c.model_calls + c.jev_calls <= l.max_calls && c.used_tokens + c.reserved_tokens <= l.max_tokens
        && c.steps <= l.max_steps && c.iterations <= l.max_iterations && c.jev_calls <= l.max_jev_calls
        && l.max_jev_calls <= l.max_calls, "PROTOCOL_COUNTERS_EXHAUSTED");
      requireThat(c.repeats === 0 || p.previous_candidate_sha256 !== null, "PROTOCOL_PREVIOUS_CANDIDATE_REQUIRED");
      break;
    }
    case "model_request": {
      messages(frame.payload.request.messages);
      const names = frame.payload.request.tools.map(t => t.name);
      requireThat(names.length === new Set(names).size, "PROTOCOL_TOOL_DUPLICATE");
      requireThat(digest(frame.payload.request) === frame.payload.snapshot_sha256, "PROTOCOL_SNAPSHOT_HASH_MISMATCH");
      break;
    }
    case "model_result": {
      const calls = frame.payload.content.filter(v => v.type === "toolCall");
      requireThat(calls.length <= 1, "PROTOCOL_MULTIPLE_TOOLS");
      requireThat(Boolean(calls.length) === (frame.payload.stop_reason === "tool_use"), "PROTOCOL_STOP_REASON_MISMATCH");
      usage(frame.payload.usage); break;
    }
    case "tool_request": {
      const p = frame.payload; candidate(p.tool, p.arguments);
      requireThat(digest({tool: p.tool, arguments: p.arguments}) === p.candidate_sha256, "PROTOCOL_CANDIDATE_HASH_MISMATCH"); break;
    }
    case "jev_request": {
      const p = frame.payload; candidate(p.candidate.tool, p.candidate.arguments);
      requireThat(digest(p.candidate) === p.candidate_sha256, "PROTOCOL_CANDIDATE_HASH_MISMATCH"); break;
    }
    case "jev_result": {
      const p = frame.payload;
      if (frame.version >= 2) {
        requireThat(p.call_state != null && p.reserved_tokens != null, 'PROTOCOL_JEV_ACCOUNTING_REQUIRED');
        if (p.call_state === 'not_sent') requireThat(p.status === 'degraded' && p.degraded_reason === 'budget_not_sent'
          && p.reserved_tokens === 0 && Object.values(p.usage).every(v => v === null), 'PROTOCOL_FALSE_NOT_SENT');
        else if (p.call_state === 'settled') requireThat(Object.values(p.usage).every(v => v !== null) && p.reserved_tokens === 0
          && p.degraded_reason !== 'budget_not_sent',
          'PROTOCOL_JEV_ACCOUNTING_INVALID');
        else requireThat(p.reserved_tokens! > 0 && p.status === 'degraded'
          && Object.values(p.usage).every(v => v === null) && p.degraded_reason !== 'budget_not_sent', 'PROTOCOL_JEV_ACCOUNTING_INVALID');
      } else requireThat(!('call_state' in p) && !('reserved_tokens' in p), 'PROTOCOL_VERSION_FEATURE_INVALID');
      requireThat((p.status === "degraded") === (p.degraded_reason !== null), "PROTOCOL_DEGRADED_REASON_INVALID");
      requireThat(p.status !== "degraded" || p.decision === "unknown", "PROTOCOL_FALSE_MATCH");
      usage(p.usage); break;
    }
  }
  requireThat(Buffer.byteLength(JSON.stringify(frame), "utf8") + 1 <= MAX_FRAME, "PROTOCOL_FRAME_TOO_LARGE");
  return frame;
}

export function validateCheckpoint(value: unknown, requireResumable = false): Checkpoint {
  const data = normalize(value);
  requireThat(checkpointSchema(data), "PROTOCOL_CHECKPOINT_INVALID");
  const cp = data as Checkpoint;
  profile(cp.scope, cp.purpose); messages(cp.messages, cp.complete || requireResumable);
  if (requireResumable) requireThat(cp.complete && !cp.pending_requests.length, "PROTOCOL_CHECKPOINT_NOT_RESUMABLE");
  for (const values of [cp.call_refs, cp.tool_refs, cp.action_refs, cp.pending_requests])
    requireThat(values.length === new Set(values).size, "PROTOCOL_CHECKPOINT_DUPLICATE_REFERENCE");
  requireThat(!cp.complete || !cp.pending_requests.length, "PROTOCOL_CHECKPOINT_BOUNDARY_INVALID");
  requireThat(cp.counters.repeats === 0 || cp.previous_candidate_sha256 !== null, "PROTOCOL_PREVIOUS_CANDIDATE_REQUIRED");
  requireThat(Buffer.byteLength(canonicalJson(cp), "utf8") <= MAX_FRAME, "PROTOCOL_CHECKPOINT_TOO_LARGE");
  return cp;
}
export function encodeFrame(value: unknown): Buffer {return Buffer.from(JSON.stringify(validateFrame(value)) + "\n", "utf8");}

export class FrameDecoder {
  private buffer = Buffer.alloc(0);
  private failed = false;
  feed(chunk: Uint8Array): Frame[] {
    requireThat(!this.failed && chunk instanceof Uint8Array, "PROTOCOL_DECODER_INVALID");
    this.buffer = Buffer.concat([this.buffer, chunk]);
    const frames: Frame[] = [];
    try {
      let end: number;
      while ((end = this.buffer.indexOf(10)) >= 0) {
        requireThat(end + 1 <= MAX_FRAME, "PROTOCOL_FRAME_TOO_LARGE");
        const raw = this.buffer.subarray(0, end); this.buffer = this.buffer.subarray(end + 1);
        let value: unknown;
        try {value = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(raw));}
        catch {throw new ProtocolError("PROTOCOL_JSON_INVALID");}
        frames.push(validateFrame(value));
      }
      requireThat(this.buffer.length < MAX_FRAME, "PROTOCOL_FRAME_TOO_LARGE");
    } catch (error) {this.failed = true; throw error;}
    return frames;
  }
  finish(): void {requireThat(!this.failed && !this.buffer.length, "PROTOCOL_PARTIAL_FRAME");}
}

export class ProtocolState {
  readonly scope: Scope;
  readonly runId: string;
  readonly sequences = {host: 0, worker: 0};
  readonly pending = new Map<string, FrameOf<"model_request"> | FrameOf<"tool_request"> | FrameOf<"jev_request">>();
  private readonly seen = new Set<string>();
  started = false;
  cancelled = false;
  terminal = false;
  start: StartPayload | null = null;
  version: number | null = null;
  constructor(scope: Scope, runId: string) {this.scope = structuredClone(scope); this.runId = runId;}
  accept(value: unknown, expectedDirection?: "host" | "worker"): Frame {
    const f = validateFrame(value);
    requireThat(this.version === null || f.version === this.version, 'PROTOCOL_VERSION_CHANGED');
    requireThat(!this.terminal, "PROTOCOL_AFTER_TERMINAL");
    requireThat(f.run_id === this.runId && canonicalJson(f.scope) === canonicalJson(this.scope), "PROTOCOL_IDENTITY_MISMATCH");
    const direction = HOST_KINDS.has(f.kind) ? "host" : "worker";
    requireThat(expectedDirection === undefined || expectedDirection === direction, "PROTOCOL_DIRECTION_INVALID");
    requireThat(f.seq === this.sequences[direction] + 1, "PROTOCOL_SEQUENCE_INVALID");
    requireThat(this.started || f.kind === "start", "PROTOCOL_START_REQUIRED");
    requireThat(!this.cancelled || ["event", "finished", "error"].includes(f.kind), "PROTOCOL_AFTER_CANCEL");
    if (f.kind === "start") requireThat(!this.started, "PROTOCOL_DUPLICATE_START");
    else if (f.kind === "model_request" || f.kind === "tool_request" || f.kind === "jev_request") {
      requireThat(!this.seen.has(f.payload.request_id) && !this.pending.size, "PROTOCOL_REQUEST_DUPLICATE_OR_OVERLAP");
      if (f.kind === "model_request") {
        requireThat(canonicalJson(f.payload.request.model) === canonicalJson(this.start!.model), "PROTOCOL_MODEL_IDENTITY_MISMATCH");
        requireThat(f.payload.request.tools.every(t => this.start!.tools.includes(t.name)), "PROTOCOL_TOOL_SCOPE_INVALID");
        requireThat(f.payload.request.max_output_tokens <= this.start!.limits.max_output_tokens, "PROTOCOL_OUTPUT_LIMIT_EXCEEDED");
      } else if (f.kind === "tool_request") requireThat(this.start!.tools.includes(f.payload.tool), "PROTOCOL_TOOL_SCOPE_INVALID");
      else {
        requireThat(this.start!.purpose === "operation" || f.version >= 2 && this.start!.purpose === 'protocol_probe', "PROTOCOL_JEV_SCOPE_INVALID");
        if (f.version === 3) requireThat(this.start!.decision_mode === 'pi_jev', 'PROTOCOL_JEV_DISABLED');
        if (f.version >= 2) requireThat(this.start!.jev != null &&
          canonicalJson(f.payload.model) === canonicalJson(this.start!.jev.model), 'PROTOCOL_JEV_MODEL_MISMATCH');
      }
    } else if (f.kind === "model_result" || f.kind === "tool_result" || f.kind === "jev_result") {
      const prior = this.pending.get(f.payload.request_id);
      requireThat(prior && prior.kind === f.kind.replace("_result", "_request"), "PROTOCOL_RESPONSE_UNCORRELATED");
      if (f.kind === "model_result" && prior.kind === "model_request")
        requireThat(canonicalJson(f.payload.model) === canonicalJson(prior.payload.request.model), "PROTOCOL_MODEL_IDENTITY_MISMATCH");
      else if (f.kind === "tool_result" && prior.kind === "tool_request")
        requireThat(f.payload.tool === prior.payload.tool && f.payload.tool_call_id === prior.payload.tool_call_id, "PROTOCOL_TOOL_RESULT_MISMATCH");
      else if (f.kind === "jev_result" && prior.kind === "jev_request")
        requireThat(["question_version", "candidate_sha256", "observation_sha256", "model"].every(k =>
          canonicalJson((f.payload as any)[k]) === canonicalJson((prior.payload as any)[k])), "PROTOCOL_JEV_BINDING_MISMATCH");
    } else if (f.kind === "finished") {
      requireThat(!this.pending.size || ["failed", "limit_reached"].includes(f.payload.status), "PROTOCOL_PENDING_AT_FINISH");
      requireThat(!this.cancelled || f.payload.status === "cancelled", "PROTOCOL_CANCEL_STATUS_INVALID");
    }
    this.sequences[direction] = f.seq;
    if (f.kind === "start") {this.started = true; this.start = structuredClone(f.payload); this.version = f.version;}
    else if (f.kind === "model_request" || f.kind === "tool_request" || f.kind === "jev_request") {
      this.pending.set(f.payload.request_id, structuredClone(f)); this.seen.add(f.payload.request_id);
    } else if (f.kind === "model_result" || f.kind === "tool_result" || f.kind === "jev_result") this.pending.delete(f.payload.request_id);
    else if (f.kind === "cancel") {this.cancelled = true; this.pending.clear();}
    else if (f.kind === "finished" || f.kind === "error") this.terminal = true;
    return f;
  }
}

export function fixtureStart(purpose: Purpose = "operation"): FrameOf<"start"> {
  const scope: Scope = purpose === "analysis"
    ? {profile: "fault_analysis", project_id: 1, result_id: 1, version: 2, expected_revision: 0,
      request_id: "fixture-analysis", evidence_sha256: "1".repeat(64), runtime_sha256: "2".repeat(64)}
    : {profile: "workflow_operation", project_id: 1, workflow_id: "fixture-workflow", stage_id: "fixture-stage",
      attempt: 1, owner: "fixture-owner", contract_sha256: "1".repeat(64), runtime_sha256: "2".repeat(64)};
  return validateFrame({version: 1, run_id: "fixture-run", seq: 1, scope, kind: "start", payload: {
    purpose, model: {provider: "fixture", model: "scripted-v1", api: "openai-completions", configuration_sha256: "3".repeat(64)},
    prompt: "Synthetic protocol task; no business authorization.",
    tools: purpose === "operation" ? [...OPERATION_TOOLS] : purpose === "protocol_probe" ? ["probe.read"] : [],
    limits: {max_calls: 10, max_tokens: 16000, max_steps: 30, max_iterations: 30, max_output_tokens: 500,
      max_jev_calls: 2, deadline_ms: 4102444800000},
    counters: {model_calls: 0, jev_calls: 0, used_tokens: 0, reserved_tokens: 0, steps: 0, iterations: 0, repeats: 0, unchanged: 0},
    approved_action_ids: purpose === "operation" ? ["fixture-action"] : [], observation_sha256: "4".repeat(64),
    previous_candidate_sha256: null}}) as FrameOf<"start">;
}

export function fixtureStartV3(purpose: Purpose, decisionMode: DecisionMode): FrameOf<'start'> {
  const value = fixtureStart(purpose);
  value.version = 3;
  value.payload.decision_mode = decisionMode;
  value.payload.jev = decisionMode === 'pi_jev' ? {
    model: {provider: 'typesafe', model: 'synthetic-jev', api: 'typesafe-systemone-v1',
      configuration_sha256: 'b'.repeat(64)},
    policy_version: 'tool_task_fit_v1', confidence_milli: 800, probability_milli: 800, max_output_tokens: 256,
  } : null;
  return validateFrame(value) as FrameOf<'start'>;
}

export function evaluateVectors(document: any): any {
  const results = [];
  for (const group of ["vectors", "sequences", "checkpoints"]) {
    for (const item of document[group]) {
      let code: string | null = null;
      try {
        if (group === "vectors") validateFrame(item.frame);
        else if (group === "checkpoints") validateCheckpoint(item.checkpoint, item.require_resumable);
        else {
          const first = item.frames[0], state = new ProtocolState(first.scope, first.run_id);
          for (const frame of item.frames) state.accept(frame);
        }
      } catch (error) {
        if (!(error instanceof ProtocolError)) throw error;
        code = error.message;
      }
      results.push({id: item.id, group, accepted: code === null, expected: item.valid, error: code});
    }
  }
  return {results, hashes: document.hashes.map((item: any) => ({id: item.id, sha256: digest(item.value)}))};
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url) && process.argv[2] === "--vectors") {
  if (!process.argv[3]) throw new ProtocolError("PROTOCOL_VECTOR_PATH_REQUIRED");
  process.stdout.write(JSON.stringify(evaluateVectors(JSON.parse(readFileSync(process.argv[3], "utf8")))) + "\n");
}
