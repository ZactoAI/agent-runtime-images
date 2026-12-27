// Asks Zacto, before each tool call (a connected app's included), whether the
// mandates this agent's owner bound it to allow it, and refuses the call unless
// they do. Anything but an allow refuses it: an error, no answer. OpenCode runs
// tools unchecked when a plugin fails to load, so the shim keeps the agent from
// becoming ready until this one is active (oc_shim.py, problem()).
import { createHash, randomUUID } from "node:crypto"

const LIMIT = 64 * 1024
const api = String(process.env.CLAWUP_API_URL || "").trim().replace(/\/+$/, "")
const token = String(process.env.OPENCLAW_GATEWAY_TOKEN || "").trim()

// Arguments too large to send are sent as their hash and size.
function parameters(input) {
  const value = input && typeof input === "object" && !Array.isArray(input) ? input : {}
  const text = JSON.stringify(value)
  if (Buffer.byteLength(text) <= LIMIT) return value
  return { sha256: createHash("sha256").update(text).digest("hex"), bytes: Buffer.byteLength(text) }
}

// A connected app's tool is `mcp__APP__TOOL`, as Zacto knows apps by.
function name(event) {
  const app = event.info?.options?.namespace
  return app ? `mcp__${app}__${event.info.name}` : String(event.tool)
}

async function refusal(event) {
  if (!api || !token) return "this agent cannot reach Zacto to ask its mandates."
  const tool = name(event)
  let status = 0
  let answer = null
  try {
    const response = await fetch(api + "/api/v1/runtime/mandates/decide", {
      method: "POST",
      headers: {
        authorization: "Bearer " + token,
        "content-type": "application/json",
        // Named, so Zacto's edge doesn't take it for an unknown bot.
        "user-agent": "clawup-mandates/1.0 (opencode)",
      },
      body: JSON.stringify({ id: randomUUID(), tool, arguments: parameters(event.input) }),
      signal: AbortSignal.timeout(12_000),
    })
    status = response.status
    answer = await response.json().catch(() => null)
  } catch {
    return "Zacto did not answer, so the tool call is refused."
  }
  if (status === 200 && answer?.decision === "allow") return null
  const refused = (answer?.decisions || [])
    .filter((d) => d && d.applies !== false && d.decision !== "allow")
    .map((d) => `${d.mandate}: ${(d.reason_codes || []).join(", ") || "refused"}`)
  const why = refused.length ? refused.join("; ") : answer?.message || answer?.error || `status ${status}`
  return `${tool} is not allowed (${why}).`
}

export default {
  id: "ai.zacto.mandates",
  async setup(ctx) {
    await ctx.tool.hook("execute.before", async (event) => {
      const why = await refusal(event)
      if (why !== null) throw new Error("Mandates: " + why)
    })
  },
}
