/**
 * Contract-layer client: talks to the addon `plan` op.
 *
 * The addon owns the 33 family / 217 op registry; this module only shapes
 * requests and turns the wire envelope into either a value or a ProtocolError.
 */
import { ProtocolError } from './protocol.mjs';

export const OPS_TIMEOUT_MS = 180000;

export async function planRequest(session, { op, args = {}, holder = 'agent', forceLease = false, timeoutMs = OPS_TIMEOUT_MS } = {}) {
  if (!session) throw new ProtocolError('no open Blender session', 'NO_SESSION');
  const payload = { ...args };
  if (forceLease) payload.force = true;
  const envelope = await session.request('plan', { op, args: payload, holder }, { timeoutMs });
  if (!envelope || envelope.ok === false) {
    const remote = (envelope && envelope.error) || {};
    const error = new ProtocolError(remote.message || 'contract op failed', remote.code || 'OPS_ERROR');
    error.remote = envelope;
    throw error;
  }
  return envelope.result;
}

export function opsCatalog(session, { family, timeoutMs } = {}) {
  return planRequest(session, { op: 'catalog', args: family ? { family } : {}, timeoutMs });
}

export function opsHelp(session, { op, family, timeoutMs } = {}) {
  return planRequest(session, { op: 'help', args: op ? { op } : family ? { family } : {}, timeoutMs });
}

export function opsStatus(session, { timeoutMs } = {}) {
  return planRequest(session, { op: 'status', timeoutMs });
}

export function opsCall(session, op, args = {}, { holder = 'agent', forceLease = false, timeoutMs } = {}) {
  return planRequest(session, { op, args, holder, forceLease, timeoutMs });
}
