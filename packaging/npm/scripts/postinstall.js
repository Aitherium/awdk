#!/usr/bin/env node
/**
 * Post-install script for the local npm wrapper.
 * Installs the Python `awdk` package using a PEP 668-safe ladder:
 *   1. Already installed (`adk`/`awdk` on PATH, managed venv, or `import adk`)
 *   2. `uv tool install --upgrade awdk`
 *   3. `pipx install awdk` (or `pipx upgrade awdk`)
 *   4. Isolated venv at `~/.aither/venvs/awdk` (PEP 668-safe on Debian/Ubuntu/macOS)
 *   5. Guarded `--user` fallback (`--break-system-packages` ONLY if opted in via
 *      `AITHER_ALLOW_BREAK_SYSTEM_PACKAGES=1`).
 */

const { execFileSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const VENV_DIR = path.join(os.homedir(), ".aither", "venvs", "awdk");

function managedVenvBin(name) {
  const isWin = process.platform === "win32";
  const binDir = isWin ? "Scripts" : "bin";
  const exe = isWin ? `${name}.exe` : name;
  return path.join(VENV_DIR, binDir, exe);
}

function commandExists(cmd, args = ["--version"]) {
  try {
    execFileSync(cmd, args, {
      stdio: ["pipe", "pipe", "pipe"],
      timeout: 5000,
    });
    return true;
  } catch {
    return false;
  }
}

function findPython() {
  const candidates = process.platform === "win32"
    ? [["py", ["-3"]], ["python", []], ["python3", []]]
    : [["python3", []], ["python", []]];
  for (const [cmd, prefix] of candidates) {
    try {
      const version = execFileSync(
        cmd,
        [...prefix, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
        {
          encoding: "utf-8",
          stdio: ["pipe", "pipe", "pipe"],
          timeout: 5000,
        }
      ).trim();
      const [maj, min] = version.split(".").map((n) => parseInt(n, 10));
      if (maj > 3 || (maj === 3 && min >= 10)) {
        return { cmd, prefix };
      }
    } catch {
      // try next
    }
  }
  return null;
}

function isAwdkInstalled(python) {
  if (fs.existsSync(managedVenvBin("adk"))) {
    return true;
  }
  if (commandExists("adk", ["--version"]) || commandExists("awdk", ["--version"])) {
    return true;
  }
  if (python) {
    try {
      execFileSync(python.cmd, [...python.prefix, "-c", "import adk"], {
        stdio: ["pipe", "pipe", "pipe"],
        timeout: 5000,
      });
      return true;
    } catch {
      // not importable in this interpreter
    }
  }
  return false;
}

function installWithVenv(python) {
  const venvPy = managedVenvBin("python");
  if (!fs.existsSync(venvPy)) {
    fs.mkdirSync(path.dirname(VENV_DIR), { recursive: true });
    execFileSync(python.cmd, [...python.prefix, "-m", "venv", VENV_DIR], {
      stdio: "inherit",
      timeout: 60000,
    });
  }
  execFileSync(venvPy, ["-m", "pip", "install", "--quiet", "--upgrade", "awdk"], {
    stdio: "inherit",
    timeout: 180000,
  });
}

function installAwdk() {
  const python = findPython();
  if (isAwdkInstalled(python)) {
    console.log("  AitherADK Python package already installed.");
    return true;
  }

  // 1. Prefer uv (brings its own Python, completely PEP 668-safe)
  if (commandExists("uv")) {
    console.log("  Installing awdk via uv tool...");
    try {
      execFileSync("uv", ["tool", "install", "--upgrade", "awdk"], {
        stdio: "inherit",
        timeout: 180000,
      });
      console.log("  AitherADK installed via uv.");
      return true;
    } catch {
      // fall through
    }
  }

  // 2. Next prefer pipx (isolated, PEP 668-safe)
  if (commandExists("pipx")) {
    console.log("  Installing awdk via pipx...");
    try {
      execFileSync("pipx", ["install", "awdk"], {
        stdio: "inherit",
        timeout: 180000,
      });
      console.log("  AitherADK installed via pipx.");
      return true;
    } catch {
      // fall through
    }
  }

  if (!python) {
    console.log("");
    console.log("  Note: Python 3.10+ (or uv) not found. AitherADK requires Python 3.10+.");
    console.log("  Recommended: install uv (https://docs.astral.sh/uv/) then run: uv tool install awdk");
    console.log("");
    return false;
  }

  // 3. Isolated venv under ~/.aither/venvs/awdk (PEP 668-safe)
  try {
    console.log(`  Installing awdk into isolated virtualenv (${VENV_DIR})...`);
    installWithVenv(python);
    console.log("  AitherADK installed successfully.");
    return true;
  } catch {
    // fall through if python3-venv is absent
  }

  // 4. Last resort: --user install with explicit PEP 668 guard
  const pipArgs = [...python.prefix, "-m", "pip", "install", "--user", "--quiet", "awdk"];
  try {
    execFileSync(python.cmd, pipArgs, {
      encoding: "utf-8",
      stdio: ["pipe", "pipe", "pipe"],
      timeout: 180000,
    });
    console.log("  AitherADK installed successfully.");
    return true;
  } catch (err) {
    const stderr = String((err && err.stderr) || "");
    if (
      stderr.includes("externally-managed-environment") &&
      process.env.AITHER_ALLOW_BREAK_SYSTEM_PACKAGES === "1"
    ) {
      try {
        execFileSync(
          python.cmd,
          [...pipArgs, "--break-system-packages"],
          { stdio: "inherit", timeout: 180000 }
        );
        console.log("  AitherADK installed with --break-system-packages.");
        return true;
      } catch {
        // fall through to manual instructions
      }
    }
    console.log("  Auto-install could not complete (system Python may be PEP 668 externally managed).");
    console.log("  Run manually: uv tool install awdk  (or: pipx install awdk)");
    return false;
  }
}

if (require.main === module) {
  installAwdk();
  process.exit(0); // Never fail npm install in offline/minimal environments
}

module.exports = {
  VENV_DIR,
  managedVenvBin,
  findPython,
  installAwdk,
};
