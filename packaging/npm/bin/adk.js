#!/usr/bin/env node
/**
 * AitherADK CLI wrapper for local npm testing.
 *
 * Delegates to the installed Python `adk` / `awdk` CLI (avoiding any `aither`
 * binary collision with `@aitherium/awsh` / `awsh-tui`). If not yet installed,
 * runs the PEP 668-safe installer.
 *
 * Canonical install: uv tool install awdk  (or: pip install awdk)
 *
 * Usage:
 *   adk init my-agent
 *   awdk up
 */

const { execFileSync } = require("child_process");
const fs = require("fs");
const {
  managedVenvBin,
  findPython,
  installAwdk,
} = require("../scripts/postinstall.js");

function findAdkCli() {
  const venvAdk = managedVenvBin("adk");
  if (fs.existsSync(venvAdk)) {
    return { cmd: venvAdk, prefix: [] };
  }
  for (const bin of ["adk", "awdk"]) {
    try {
      execFileSync(bin, ["--version"], {
        stdio: ["pipe", "pipe", "pipe"],
        timeout: 5000,
      });
      return { cmd: bin, prefix: [] };
    } catch {
      // try next
    }
  }
  const python = findPython();
  if (python) {
    try {
      execFileSync(python.cmd, [...python.prefix, "-c", "import adk"], {
        stdio: ["pipe", "pipe", "pipe"],
        timeout: 5000,
      });
      return { cmd: python.cmd, prefix: [...python.prefix, "-m", "adk.cli"] };
    } catch {
      // not importable
    }
  }
  return null;
}

let target = findAdkCli();
if (!target) {
  installAwdk();
  target = findAdkCli();
}

if (!target) {
  console.error("Error: awdk CLI (`adk`) is not installed.");
  console.error("Install via: uv tool install awdk  (or: pipx install awdk)");
  process.exit(1);
}

try {
  execFileSync(target.cmd, [...target.prefix, ...process.argv.slice(2)], {
    stdio: "inherit",
  });
} catch (e) {
  process.exit(typeof e.status === "number" ? e.status : 1);
}
