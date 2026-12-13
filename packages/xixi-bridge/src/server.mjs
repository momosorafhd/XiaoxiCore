import { createServer } from "node:http";
import { timingSafeEqual } from "node:crypto";
import { pathToFileURL } from "node:url";
const DSH_VERSION = "0.2.1-rc.5";
const DSH_COMMIT = "b830ec950faba0a46dda564be3e2d854afed94f1";

export function createBridgeServer(
  bridge,
  { token = process.env.XIXI_BRIDGE_TOKEN } = {},
) {
  if (!token || token.length < 24)
    throw new Error(
      "Set XIXI_BRIDGE_TOKEN to a private random value of at least 24 characters.",
    );
  function authorized(req) {
    const supplied = Buffer.from(req.headers.authorization ?? "");
    const expected = Buffer.from(`Bearer ${token}`);
    return (
      supplied.length === expected.length && timingSafeEqual(supplied, expected)
    );
  }
  async function body(req, limit = 4 * 1024 * 1024) {
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
      size += chunk.length;
      if (size > limit) throw new Error("BODY_TOO_LARGE");
      chunks.push(chunk);
    }
    return JSON.parse(Buffer.concat(chunks).toString() || "{}");
  }
  return createServer(async (req, res) => {
    res.setHeader("Content-Type", "application/json; charset=utf-8");
    res.setHeader("Cache-Control", "no-store");
    const respond = (code, value) => {
      res.writeHead(code);
      res.end(JSON.stringify(value));
    };
    if (!authorized(req)) return respond(401, { error: "UNAUTHORIZED" });
    try {
      const u = new URL(req.url, "http://127.0.0.1");
      const parts = u.pathname
        .split("/")
        .filter(Boolean)
        .map(decodeURIComponent);
      let result;
      if (req.method === "GET" && u.pathname === "/health") {
        if (typeof bridge.health === "function") return respond(200, await bridge.health());
        const modelConnection=await bridge.modelConnectionHealth();
        result = {
          ok: true,
          name: "XixiBridge",
          dshVersion: DSH_VERSION,
          dshCommit: DSH_COMMIT,
          provider: bridge.provider,
          credentialPresent: modelConnection.configured,
          modelConnection,
          capabilities: [
            "create",
            "resume",
            "followup",
            "cancel-keepInbox",
            "raw-history",
            "surface",
            "current-pressure",
            "native-compaction",
            "tools",
          ],
        };
      } else if (req.method === "GET" && u.pathname === "/prompt-policy/capabilities") {
        if(typeof bridge.promptPolicyCapabilities!=="function")return respond(404,{error:"PROMPT_POLICY_CAPABILITIES_UNAVAILABLE"});
        result=await bridge.promptPolicyCapabilities();
      } else if (req.method === "GET" && u.pathname === "/models")
        result = await bridge.modelCatalog();
      else if (req.method === "GET" && u.pathname === "/plugins")
        result = await bridge.pluginInventory();
      else if (req.method === "POST" && parts[0] === "plugins" && parts[1])
        result = await bridge.updatePlugin(parts[1], await body(req));
      else if (req.method === "GET" && parts[0] === "maintenance" && parts[1])
        result = await bridge.maintenanceStatus(
          parts[1],
          Number(u.searchParams.get("attempt") ?? 0),
        );
      else if (
        req.method === "POST" &&
        parts[0] === "maintenance" &&
        parts[1] &&
        parts[2] === "stop"
      ) {
        const request = await body(req);
        result = await bridge.stopMaintenance(parts[1], request.attempt ?? 0);
      } else if (req.method === "POST" && u.pathname === "/sessions")
        result = await bridge.session(await body(req));
      else if (req.method === "POST" && u.pathname === "/maintenance")
        result = await bridge.maintenance(await body(req));
      else if (req.method === "POST" && u.pathname === "/tasks/run")
        result = await bridge.task(await body(req));
      else if (req.method === "POST" && parts[0] === "tasks" && parts[1] && parts[2] === "cancel")
        result = await bridge.cancelTask(parts[1]);
      else if (req.method === "GET" && parts[0] === "tasks" && parts[1])
        result = await bridge.taskStatus(parts[1]);
      else if (parts[0] === "sessions" && parts[1]) {
        const id = parts[1];
        if (req.method === "POST" && parts[2] === "deliver")
          result = await bridge.deliver(id, await body(req, 60 * 1024 * 1024));
        else if (req.method === "POST" && parts[2] === "release")
          result = await bridge.releaseSession(id, await body(req));
        else if (req.method === "GET" && parts[2] === "context")
          result = await bridge.contextInventory(id);
        else if (
          req.method === "POST" &&
          parts[2] === "inputs" &&
          parts[3] &&
          parts[4] === "quarantine"
        )
          result = await bridge.quarantine(id, parts[3], await body(req));
        else if (req.method === "GET" && parts[2] === "state")
          result = await bridge.state(id);
        else if (req.method === "GET" && parts[2] === "usage")
          result = await bridge.usage(id);
        else if (req.method === "GET" && parts[2] === "dialogue" && bridge.dialogue)
          result = await bridge.dialogue(id);
        else if (req.method === "POST" && parts[2] === "work-notice" && bridge.remindWork)
          result = await bridge.remindWork(id, await body(req));
        else if (req.method === "POST" && parts[2] === "steer" && bridge.steer)
          result = await bridge.steer(id, await body(req, 60 * 1024 * 1024));
        else if (req.method === "GET" && parts[2] === "steer" && parts[3] && bridge.steerStatus)
          result = bridge.steerStatus(id, parts[3]);
        else if (req.method === "GET" && parts[2] === "inputs" && parts[3])
          result = await bridge.input(id, parts[3]);
        else if (req.method === "GET" && parts[2] === "history")
          result = bridge.history ? await bridge.history(id) : await bridge.ctx.sessionQuery.readSession(id);
        else if (req.method === "GET" && parts[2] === "surface")
          result = bridge.surface ? await bridge.surface(id) : await bridge.ctx.sessionQuery.readSurface(id);
        else if (req.method === "POST" && parts[2] === "cancel")
          result = await bridge.cancel(id, await body(req));
        else return respond(404, { error: "NOT_FOUND" });
      } else return respond(404, { error: "NOT_FOUND" });
      respond(200, result);
    } catch (error) {
      respond(400, {
        ok: false,
        error: {
          code: error.code ?? "BRIDGE_ERROR",
          message: String(error.message ?? error),
          retryable: false,
        },
      });
    }
  });
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  const token = process.env.XIXI_BRIDGE_TOKEN;
  if (!token || token.length < 24)
    throw new Error(
      "Set XIXI_BRIDGE_TOKEN to a private random value of at least 24 characters.",
    );
  process.umask(0o077);
  if(process.env.XIXI_BRIDGE_MODE !== "embedded-test") throw new Error("Load existing-dsh-plugin.mjs into the existing DSH host. Standalone embedded runtime is disabled by default; embedded-test is for isolated legacy tests only.");
  const { XixiBridge } = await import("./runtime.mjs");
  const { httpCoreEvent } = await import("./tools.mjs");
  const bridge = await XixiBridge.open({ eventCallback: httpCoreEvent });
  const server = createBridgeServer(bridge, { token });
  const port = Number(process.env.XIXI_BRIDGE_PORT ?? 8766);
  server.listen(port, "127.0.0.1", () =>
    console.log(
      JSON.stringify({
        service: "XixiBridge",
        host: "127.0.0.1",
        port,
        dshVersion: DSH_VERSION,
      }),
    ),
  );
  async function close() {
    server.close();
    await bridge.close();
    process.exit(0);
  }
  process.on("SIGTERM", close);
  process.on("SIGINT", close);
}
