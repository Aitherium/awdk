#!/usr/bin/env node
/**
 * AitherADK CLI wrapper for npm distribution.
 *
 * Delegates directly to `python -m adk.cli` (avoiding any `aither` binary
 * collision with `@aitherium/awsh` / `awsh-tui`). If `awdk` is not yet
 * importable in the detected Python 3.10+ environment, installs it via pip.
 *
 * Usage:
 *   adk init my-agent
 *   awdk up
 */

const { execFileSync } = require("child_process");

function findPython() {
  for (const cmd of ["python3", "python", "py"]) {
    try {
      const version = execFileSync(cmd, ["-c", "import sys; print(sys.version_info[:2])"], {
        encoding: "utf-8",
        stdio: ["pipe", "pipe", "pipe"],
        timeout: 5000,
      }).trim();
      const match = version.match(/\((\d+), (\d+)\)/);
      if (match && (parseInt(match[1], 10) > 3 || (parseInt(match[1], 10) === 3 && parseInt(match[2], 10) >= 10))) {
        return cmd;
      }
    } catch {
      // try next
    }
  }
  return null;
}

function hasAdk(python) {
  try {
    execFileSync(python, ["-c", "import adk"], {
      stdio: ["pipe", "pipe", "pipe"],
      timeout: 5000,
    });
    return true;
  } catch {
    return false;
  }
}

const python = findPython();
if (!python) {
  console.error("Error: Python 3.10+ is required but not found.");
  console.error("");
  console.error("Install Python:");
  console.error("  Windows: winget install Python.Python.3.12");
  console.error("  macOS:   brew install python@3.12");
  console.error("  Linux:   sudo apt install python3.12");
  process.exit(1);
}

if (!hasAdk(python)) {
  console.log("Installing awdk Python package...");
  try {
    execFileSync(python, ["-m", "pip", "install", "--quiet", "awdk"], {
      stdio: "inherit",
    });
  } catch (e) {
    console.error("Failed to install awdk. Try: pip install awdk");
    process.exit(e.status || 1);
  }
}

try {
  execFileSync(python, ["-m", "adk.cli"].concat(process.argv.slice(2)), {
    stdio: "inherit",
  });
} catch (e) {
  process.exit(e.status || 1);
}
