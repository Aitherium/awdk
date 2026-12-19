#!/usr/bin/env python3.11
"""AitherBench MCP stdio server (pure Python stdlib, -S safe).

Exposes four benchmarking tools over MCP JSON-RPC 2.0 stdio:
  - bench_jobs(base_url="")
  - bench_job_detail(job_name, base_url="")
  - bench_head_to_head(endpoint_a, model_a, endpoint_b, model_b, suite="quick", ...)
  - bench_regrade(job_name, judge_model="deepseek/deepseek-v4-pro", judge_votes=3, ...)
"""
from __future__ import annotations

import json
import os
import shlex
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SERVER_INFO = {
    "name": "aitherbench",
    "version": "1.0.0",
}
PROTOCOL_VERSION = "2024-11-05"

DEFAULT_BASE_URLS = [
    "http://127.0.0.1:4196",
    "https://live.agentvs.ai",
]
BENCH_PYTHONPATH = os.environ.get("AITHERBENCH_PYTHONPATH", "")
AITHERBENCH_AB_SCRIPT = os.environ.get("AITHERBENCH_AB_SCRIPT", "")
PYTHON_BIN = os.environ.get("AITHERBENCH_PYTHON", "/usr/bin/python3.11")


def _candidate_base_urls(base_url: str = "") -> list[str]:
    urls: list[str] = []
    if base_url and base_url.strip():
        urls.append(base_url.strip().rstrip("/"))
    for u in DEFAULT_BASE_URLS:
        if u not in urls:
            urls.append(u)
    return urls


def _ssl_context_for(url: str) -> ssl.SSLContext | None:
    if not url.startswith("https://"):
        return None
    ca_bundle = os.environ.get("AITHER_CA_BUNDLE", "").strip()
    if ca_bundle and os.path.isfile(ca_bundle):
        ctx = ssl.create_default_context(cafile=ca_bundle)
        return ctx
    return ssl.create_default_context()


def _http_get_json(url: str, timeout: float = 8.0) -> tuple[bool, Any, str]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "aitherbench-mcp/1.0.0",
        },
        method="GET",
    )
    try:
        ctx = _ssl_context_for(url)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return True, json.loads(raw), ""
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return False, None, f"HTTP {exc.code} from {url}: {body}"
    except Exception as exc:
        return False, None, f"{type(exc).__name__} from {url}: {exc}"


def _fetch_with_fallback(path: str, base_url: str = "") -> tuple[str | None, Any, list[str]]:
    errors: list[str] = []
    for base in _candidate_base_urls(base_url):
        full_url = f"{base}{path}"
        ok, data, err = _http_get_json(full_url)
        if ok:
            return full_url, data, errors
        errors.append(err)
    return None, None, errors


def tool_bench_jobs(args: dict[str, Any]) -> dict[str, Any]:
    base_url = str(args.get("base_url") or "")
    source_url, data, errors = _fetch_with_fallback("/api/bench/jobs", base_url=base_url)
    if source_url is None or not isinstance(data, dict):
        return {
            "ok": False,
            "error": "Failed to fetch live benchmark jobs from all candidate endpoints.",
            "attempts": errors,
        }
    raw_jobs = data.get("jobs") or []
    jobs = []
    for j in raw_jobs:
        if not isinstance(j, dict):
            continue
        done = int(j.get("done") or 0)
        passed = int(j.get("passed") or 0)
        pass_pct = round((passed / done) * 100.0, 1) if done > 0 else 0.0
        jobs.append({
            "job": j.get("job"),
            "started": j.get("started", 0),
            "done": done,
            "running": j.get("running", 0),
            "passed": passed,
            "pass_pct": pass_pct,
            "exceptions": j.get("exceptions", 0),
            "cost_usd": j.get("cost_usd", 0.0),
            "updated_at": j.get("updated_at"),
        })
    return {
        "ok": True,
        "source_url": source_url,
        "job_count": len(jobs),
        "jobs": jobs,
    }


def tool_bench_job_detail(args: dict[str, Any]) -> dict[str, Any]:
    job_name = str(args.get("job_name") or "").strip()
    if not job_name:
        return {"ok": False, "error": "job_name is required"}
    base_url = str(args.get("base_url") or "")
    encoded = urllib.parse.quote(job_name, safe="")
    source_url, data, errors = _fetch_with_fallback(f"/api/bench/jobs/{encoded}", base_url=base_url)
    if source_url is None or not isinstance(data, dict):
        return {
            "ok": False,
            "job": job_name,
            "error": f"Failed to fetch detail for job '{job_name}'.",
            "attempts": errors,
        }
    summary = data.get("summary") or {}
    trials_out = []
    for t in data.get("trials") or []:
        if not isinstance(t, dict):
            continue
        last_ev = t.get("last_event") if isinstance(t.get("last_event"), dict) else {}
        trials_out.append({
            "trial": t.get("trial"),
            "label": t.get("label"),
            "status": t.get("status"),
            "reward": t.get("reward"),
            "rubric_agg": t.get("rubric_agg"),
            "rubrics_passed": t.get("rubrics_passed"),
            "rubrics_total": t.get("rubrics_total"),
            "score_unit": t.get("score_unit"),
            "is_qa": t.get("is_qa"),
            "cost_usd": t.get("cost_usd"),
            "tool_calls": t.get("tool_calls"),
            "writes": t.get("writes"),
            "turns": t.get("turns"),
            "answer_bytes": t.get("answer_bytes"),
            "desk_chain": t.get("desk_chain"),
            "neon_skipped": t.get("neon_skipped"),
            "exc": t.get("exc"),
            "last_lane": last_ev.get("lane"),
            "last_model": last_ev.get("model"),
            "answer_submitted": last_ev.get("answer_submitted"),
        })
    return {
        "ok": True,
        "source_url": source_url,
        "job": data.get("job", job_name),
        "disk_free_gib": data.get("disk_free_gib"),
        "summary": summary,
        "trial_count": len(trials_out),
        "trials": trials_out,
    }


def _inspect_gguf(path_str: str) -> dict[str, Any]:
    if not path_str:
        return {
            "provided": False,
            "verify_cmd": "stat -c '%s %n' /path/to/model.gguf && sha256sum /path/to/model.gguf",
        }
    p = Path(path_str)
    if p.is_file():
        st = p.stat()
        return {
            "provided": True,
            "exists": True,
            "path": str(p),
            "exact_bytes": st.st_size,
            "gib": round(st.st_size / (1024 ** 3), 4),
            "verify_cmd": f"stat -c '%s %n' {shlex.quote(str(p))} && sha256sum {shlex.quote(str(p))}",
        }
    return {
        "provided": True,
        "exists": False,
        "path": path_str,
        "verify_cmd": f"stat -c '%s %n' {shlex.quote(path_str)} && sha256sum {shlex.quote(path_str)}",
    }


def _probe_batch1_endpoint(endpoint: str, model: str, max_tokens: int = 96, timeout: float = 30.0) -> dict[str, Any]:
    url = endpoint.rstrip("/")
    if not url.endswith("/chat/completions"):
        if url.endswith("/v1"):
            url = f"{url}/chat/completions"
        else:
            url = f"{url}/v1/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": "Write a 3-line Python function to compute Fibonacci(n) iteratively."}
        ],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "aitherbench-mcp/1.0.0",
    }
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("AITHER_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    t0 = time.perf_counter()
    first_tok_t: float | None = None
    chunks = 0
    completion_tokens = 0
    try:
        ctx = _ssl_context_for(url)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    ev = json.loads(body)
                except json.JSONDecodeError:
                    continue
                if isinstance(ev.get("usage"), dict) and ev["usage"].get("completion_tokens"):
                    completion_tokens = int(ev["usage"]["completion_tokens"])
                choices = ev.get("choices") or []
                if choices:
                    delta = choices[0].get("delta") or {}
                    if delta.get("content") or delta.get("reasoning_content"):
                        if first_tok_t is None:
                            first_tok_t = time.perf_counter()
                        chunks += 1
        t_end = time.perf_counter()
        total_s = max(t_end - t0, 1e-6)
        ttft_s = (first_tok_t - t0) if first_tok_t is not None else total_s
        decode_s = max(t_end - (first_tok_t or t0), 1e-6)
        toks = completion_tokens if completion_tokens > 0 else chunks
        return {
            "ok": True,
            "endpoint": url,
            "model": model,
            "batch": 1,
            "ttft_ms": round(ttft_s * 1000.0, 1),
            "total_s": round(total_s, 3),
            "completion_tokens": toks,
            "batch1_tps": round(toks / decode_s, 2) if toks > 0 else 0.0,
        }
    except Exception as exc:
        return {
            "ok": False,
            "endpoint": url,
            "model": model,
            "batch": 1,
            "error": f"{type(exc).__name__}: {exc}",
        }


def tool_bench_head_to_head(args: dict[str, Any]) -> dict[str, Any]:
    endpoint_a = str(args.get("endpoint_a") or "").strip()
    model_a = str(args.get("model_a") or "").strip()
    endpoint_b = str(args.get("endpoint_b") or "").strip()
    model_b = str(args.get("model_b") or "").strip()
    suite = str(args.get("suite") or "quick").strip().lower()
    mode = str(args.get("mode") or "self_hosted").strip().lower()
    gguf_path_a = str(args.get("gguf_path_a") or "").strip()
    gguf_path_b = str(args.get("gguf_path_b") or "").strip()
    execute = bool(args.get("execute", False))

    if not all([endpoint_a, model_a, endpoint_b, model_b]):
        return {
            "ok": False,
            "error": "endpoint_a, model_a, endpoint_b, and model_b are all required.",
        }

    billing_profile = (
        {
            "mode": "self_hosted",
            "estimated_api_cost_usd": 0.0,
            "description": "Free self-hosted local silicon or BYOK endpoint ($0.00 metered platform spend).",
        }
        if mode != "hosted_metered"
        else {
            "mode": "hosted_metered",
            "estimated_api_cost_usd": "metered_per_token",
            "description": "Hosted metered API / frontier judge mode (track cost_usd per trial and compare against local).",
        }
    )

    ab_cmd_a = (
        f"{PYTHON_BIN} {shlex.quote(AITHERBENCH_AB_SCRIPT)} "
        f"--model {shlex.quote(model_a)} --url {shlex.quote(endpoint_a)} "
        f"--json /tmp/aitherbench-arm-a.json"
    )
    ab_cmd_b = (
        f"{PYTHON_BIN} {shlex.quote(AITHERBENCH_AB_SCRIPT)} "
        f"--model {shlex.quote(model_b)} --url {shlex.quote(endpoint_b)} "
        f"--json /tmp/aitherbench-arm-b.json"
    )

    probe_snippet = (
        f"{PYTHON_BIN} -c \"import json,time,urllib.request; "
        "p=lambda u,m:(lambda t0,r:(round((time.perf_counter()-t0)*1000,1),json.loads(r.read())['usage']))"
        "(time.perf_counter(),urllib.request.urlopen(urllib.request.Request(u.rstrip('/')+'/v1/chat/completions',"
        "data=json.dumps({'model':m,'messages':[{'role':'user','content':'Write iterative fibonacci in Python'}],"
        "'max_tokens':96,'temperature':0}).encode(),headers={'Content-Type':'application/json'}),timeout=30)); "
        f"print('ARM_A',p({endpoint_a!r},{model_a!r})); print('ARM_B',p({endpoint_b!r},{model_b!r}))\""
    )

    result: dict[str, Any] = {
        "ok": True,
        "suite": suite,
        "same_silicon_gates": {
            "mandatory_batch_size": 1,
            "required_metrics": [
                "batch=1 single-agent TPS (decode tokens/sec)",
                "batch=1 TTFT (ms)",
                "exact GGUF file byte size (stat -c '%s %n') + SHA-256",
                "billing mode (self_hosted $0.00 vs hosted_metered)",
            ],
            "anti_cheat_rule": "Never report batched throughput (batch>1) as single-agent interactive speed, and never trust quantization labels without exact GGUF byte count.",
        },
        "billing": billing_profile,
        "arm_a": {
            "endpoint": endpoint_a,
            "model": model_a,
            "gguf": _inspect_gguf(gguf_path_a),
            "hard_oracle_14d_cmd": ab_cmd_a,
        },
        "arm_b": {
            "endpoint": endpoint_b,
            "model": model_b,
            "gguf": _inspect_gguf(gguf_path_b),
            "hard_oracle_14d_cmd": ab_cmd_b,
        },
        "commands": {
            "batch1_latency_probe_cmd": probe_snippet,
            "arm_a_ab14_cmd": ab_cmd_a,
            "arm_b_ab14_cmd": ab_cmd_b,
        },
    }

    if execute:
        result["live_probe"] = {
            "arm_a": _probe_batch1_endpoint(endpoint_a, model_a),
            "arm_b": _probe_batch1_endpoint(endpoint_b, model_b),
        }

    return result


def tool_bench_regrade(args: dict[str, Any]) -> dict[str, Any]:
    job_name = str(args.get("job_name") or "").strip()
    if not job_name:
        return {"ok": False, "error": "job_name is required"}
    judge_model = str(args.get("judge_model") or "deepseek/deepseek-v4-pro").strip()
    judge_votes = int(args.get("judge_votes") or 3)
    force = bool(args.get("force", False))
    root = str(args.get("root") or "").strip()
    execute = bool(args.get("execute", False))

    lower_m = judge_model.lower()
    is_openai_risk = any(
        lower_m.startswith(pfx) for pfx in ("openai/", "gpt-", "o1", "o3", "o4")
    )

    cmd_parts = [
        PYTHON_BIN,
        "-m",
        "coding_agent_index.cli",
        "regrade",
        "--job",
        job_name,
        "--judge-model",
        judge_model,
        "--judge-votes",
        str(judge_votes),
    ]
    if root:
        cmd_parts.extend(["--root", root])
    if force:
        cmd_parts.append("--force")

    shell_cmd = (
        f"PYTHONPATH={shlex.quote(BENCH_PYTHONPATH)} "
        + " ".join(shlex.quote(p) for p in cmd_parts)
    )

    out: dict[str, Any] = {
        "ok": True,
        "job_name": job_name,
        "judge_model": judge_model,
        "judge_votes": judge_votes,
        "force": force,
        "command": shell_cmd,
        "cyber_policy_safe": not is_openai_risk,
        "judge_guidance": (
            "WARNING: OpenAI judge models frequently trigger cyber_policy refusals on security/infra SWE-Atlas-QnA rubrics. "
            "Prefer deepseek/deepseek-v4-pro with judge_votes=3."
            if is_openai_risk
            else "Non-refusal multi-vote judge configuration (avoids OpenAI cyber_policy refusals; majority vote across 3 calls)."
        ),
        "billing_note": "Use self-hosted/BYOK judge keys for transparent direct billing, or hosted metered judge mode when auditing official SWE-Atlas-QnA runs.",
    }

    if execute:
        env = dict(os.environ)
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{BENCH_PYTHONPATH}:{prev_pp}" if prev_pp else BENCH_PYTHONPATH
        try:
            proc = subprocess.run(
                cmd_parts,
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            out["executed"] = True
            out["returncode"] = proc.returncode
            out["stdout_tail"] = proc.stdout[-2000:]
            out["stderr_tail"] = proc.stderr[-2000:]
            if proc.returncode != 0:
                out["ok"] = False
        except Exception as exc:
            out["executed"] = True
            out["ok"] = False
            out["error"] = f"{type(exc).__name__}: {exc}"
    else:
        out["executed"] = False

    return out


TOOLS = [
    {
        "name": "bench_jobs",
        "description": (
            "List live AitherBench jobs (Harbor, SWE-Atlas-QnA, Terminal-Bench 4.1) from "
            "http://127.0.0.1:4196/api/bench/jobs with automatic fallback to https://live.agentvs.ai/api/bench/jobs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "base_url": {
                    "type": "string",
                    "description": "Optional override base URL (defaults to http://127.0.0.1:4196 then https://live.agentvs.ai).",
                    "default": "",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "bench_job_detail",
        "description": (
            "Fetch per-trial scores, partial rubrics/tests, spend, lane counts, and desk chains "
            "for a specific AitherBench job."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_name": {
                    "type": "string",
                    "description": "Exact benchmark job name (from bench_jobs).",
                },
                "base_url": {
                    "type": "string",
                    "description": "Optional override base URL.",
                    "default": "",
                },
            },
            "required": ["job_name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bench_head_to_head",
        "description": (
            "Build (and optionally probe live) a structured same-silicon head-to-head comparison between "
            "two endpoints/models, always pairing batch=1 single-agent TPS & TTFT, exact GGUF byte-size checks, "
            "and free self-hosted/BYOK vs hosted metered mode."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "endpoint_a": {"type": "string", "description": "Base URL for Arm A OpenAI-compatible endpoint."},
                "model_a": {"type": "string", "description": "Model ID for Arm A."},
                "endpoint_b": {"type": "string", "description": "Base URL for Arm B OpenAI-compatible endpoint."},
                "model_b": {"type": "string", "description": "Model ID for Arm B."},
                "suite": {
                    "type": "string",
                    "description": "Benchmark suite profile (quick, ab14, full, harbor).",
                    "default": "quick",
                },
                "mode": {
                    "type": "string",
                    "enum": ["self_hosted", "hosted_metered"],
                    "description": "Billing mode: free self_hosted (local/BYOK) vs hosted_metered.",
                    "default": "self_hosted",
                },
                "gguf_path_a": {
                    "type": "string",
                    "description": "Optional local GGUF file path for Arm A exact byte verification.",
                    "default": "",
                },
                "gguf_path_b": {
                    "type": "string",
                    "description": "Optional local GGUF file path for Arm B exact byte verification.",
                    "default": "",
                },
                "execute": {
                    "type": "boolean",
                    "description": "If true, runs a live batch=1 streaming TTFT/TPS probe against both endpoints.",
                    "default": False,
                },
            },
            "required": ["endpoint_a", "model_a", "endpoint_b", "model_b"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bench_regrade",
        "description": (
            "Build (or execute) a coding_agent_index.cli regrade command using a non-refusal multi-vote judge "
            "(default: deepseek/deepseek-v4-pro, 3 votes) to avoid OpenAI cyber_policy refusals."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_name": {"type": "string", "description": "Job directory name under <root>/jobs/."},
                "judge_model": {
                    "type": "string",
                    "description": "Judge model ID (default: deepseek/deepseek-v4-pro).",
                    "default": "deepseek/deepseek-v4-pro",
                },
                "judge_votes": {
                    "type": "integer",
                    "description": "Number of majority-vote judge passes (default: 3).",
                    "default": 3,
                    "minimum": 1,
                },
                "force": {
                    "type": "boolean",
                    "description": "Re-grade even already-graded trials.",
                    "default": False,
                },
                "root": {
                    "type": "string",
                    "description": "Optional benchmark root directory override.",
                    "default": "",
                },
                "execute": {
                    "type": "boolean",
                    "description": "If true, executes coding_agent_index.cli regrade immediately.",
                    "default": False,
                },
            },
            "required": ["job_name"],
            "additionalProperties": False,
        },
    },
]

TOOL_HANDLERS = {
    "bench_jobs": tool_bench_jobs,
    "bench_job_detail": tool_bench_job_detail,
    "bench_head_to_head": tool_bench_head_to_head,
    "bench_regrade": tool_bench_regrade,
}


def _read_message() -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message from stdin, supporting NDJSON and Content-Length framing."""
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = sys.stdin.buffer.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = sys.stdin.buffer.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_message(msg: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        sys.stdout.buffer.write(header + encoded)
    else:
        sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and require no response
    if req_id is None and method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver or PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name") if isinstance(params, dict) else None
        arguments = params.get("arguments") if isinstance(params, dict) else {}
        if not isinstance(arguments, dict):
            arguments = {}
        handler = TOOL_HANDLERS.get(str(name))
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }
        try:
            payload = handler(arguments)
            is_err = not bool(payload.get("ok", True))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
                    "isError": is_err,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    while True:
        try:
            req, framing = _read_message()
        except Exception as exc:
            sys.stderr.write(f"aitherbench-mcp parse error: {exc}\n")
            sys.stderr.flush()
            continue
        if req is None:
            break
        resp = _handle_request(req)
        if resp is not None:
            _write_message(resp, framing)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
