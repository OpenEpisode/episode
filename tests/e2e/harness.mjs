// Shared helpers for the optional real-browser tests: load Playwright, start the
// application on a free port with a throwaway data directory, and seed data
// through the public API. Nothing here touches CI or a live installation.
import { spawn, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const repoDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");

/** Playwright from normal resolution, or from EPISODE_E2E_PLAYWRIGHT (a directory with node_modules/playwright). */
export function loadPlaywright() {
  const roots = [process.env.EPISODE_E2E_PLAYWRIGHT, process.cwd(), repoDir].filter(Boolean);
  for (const root of roots) {
    try {
      return createRequire(path.join(root, "package.json"))("playwright");
    } catch { /* try the next root */ }
  }
  throw new Error("Playwright was not found. See tests/e2e/README.md.");
}

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
    server.on("error", reject);
  });
}

const python = () => (process.env.EPISODE_E2E_PYTHON
  ? { cmd: process.env.EPISODE_E2E_PYTHON, args: [] }
  : { cmd: "uv", args: ["run", "python"] });

export async function startApp() {
  const port = await freePort();
  const root = mkdtempSync(path.join(os.tmpdir(), "episode-e2e-"));
  const dataDir = path.join(root, "data");
  const configPath = path.join(root, "config.json");
  writeFileSync(configPath, JSON.stringify({
    data_dir: dataDir, api_host: "127.0.0.1", api_port: port, log_level: "WARNING",
    connectors: [{ type: "event_api", enabled: true, settings: { name: "Event API", path: "/api/v1/events", max_payload_bytes: 65536 } }],
    plugins: [],
  }));
  const baseUrl = `http://127.0.0.1:${port}`;
  let child = null;

  async function start() {
    const { cmd, args } = python();
    child = spawn(cmd, [...args, "-m", "episode"], {
      cwd: repoDir, env: { ...process.env, EPISODE_CONFIG: configPath }, stdio: "ignore",
    });
    for (let attempt = 0; attempt < 120; attempt += 1) {
      try {
        if ((await fetch(`${baseUrl}/health`)).ok) return;
      } catch { /* not up yet */ }
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    throw new Error("the application did not start");
  }

  async function stop() {
    if (!child) return;
    const exited = new Promise(resolve => child.once("exit", resolve));
    child.kill("SIGTERM");
    await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 15000))]);
    if (child.exitCode === null) child.kill("SIGKILL");
    child = null;
  }

  await start();
  return {
    baseUrl, dataDir,
    stop, restart: async () => { await stop(); await start(); },
    cleanup: async () => { await stop(); rmSync(root, { recursive: true, force: true }); },
  };
}

export async function post(baseUrl, route, body, method = "POST") {
  const response = await fetch(baseUrl + route, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return { ok: response.ok, status: response.status, json: await response.json().catch(() => null) };
}

/** Areas, three cameras, one Event (which also creates a Receipt), and one snapshot Evidence record. */
export async function seed(app) {
  const ids = {};
  // An unconfirmed retention policy sends the operator to the onboarding page, so confirm it first.
  const retention = await post(app.baseUrl, "/api/v1/settings/retention", { enabled: true, retention_days: 30 }, "PUT");
  if (!retention.ok) throw new Error(`confirming retention failed: ${retention.status}`);
  await post(app.baseUrl, "/api/v1/areas", { id: "front", name: "Front yard", location: "Outside" });
  await post(app.baseUrl, "/api/v1/areas", { id: "back", name: "Back yard", location: "Outside" });
  for (const n of [1, 2, 3]) {
    const made = await post(app.baseUrl, "/api/v1/devices", {
      id: `cam${n}`, name: `Camera ${n}`, device_type: "camera", area_id: "front", enabled: true, setup_state: "ready", ip_address: `192.0.2.${10 + n}`,
    });
    if (!made.ok) throw new Error(`seeding cam${n} failed: ${made.status}`);
  }
  const event = await post(app.baseUrl, "/api/v1/events", { device_id: "cam1", event_type: "motion", source: "e2e" });
  if (!event.ok) throw new Error(`seeding the Event failed: ${event.status}`);
  ids.eventId = event.json.event_id;
  ids.episodeId = event.json.episode_id;
  // Evidence is written straight into the database, so the application must be stopped.
  await app.stop();
  const { cmd, args } = python();
  const run = spawnSync(cmd, [...args, path.join(repoDir, "tests/e2e/seed_evidence.py"), app.dataDir, ids.eventId, ids.episodeId], {
    cwd: repoDir, encoding: "utf8",
  });
  if (run.status !== 0) throw new Error(`seeding Evidence failed: ${run.stderr || run.stdout}`);
  await app.restart();
  return ids;
}
