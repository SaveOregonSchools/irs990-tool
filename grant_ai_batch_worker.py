#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
grant_ai_batch_worker.py

Ollama or opt-in Codex CLI worker for grant-recipient packets exported by grant_ai_assist_v1.py.

This script DOES NOT need the IRS 990 SQLite database. It reads JSONL packet files
created on the Windows/database machine, sends the evidence to the selected
provider, and writes importable decision JSONL files that can be
copied back to Windows and imported with:

    python grant_ai_assist_v1.py import-adjudication-decision-dir --in-dir <decision_dir> --dry-run

Key features:
- Resumable per input file. Existing output decisions are read and skipped unless
  --overwrite is used.
- Writes one decision file per input packet file, for example:
      adjudication_packets_000001.jsonl -> decisions_000001.jsonl
- Writes separate error files so failed model calls can be retried later.
- Supports client-side parallel requests with --parallel-workers. Actual speedup
  depends on the local hardware or hosted service limits.
- Disables thinking by default to avoid models returning only hidden reasoning
  and empty message.content.
- v1.27 adds --error-retries / --retry-backoff-seconds for transient
  Ollama/JSON failures, --candidate-id-retries for cases where the model
  tries to select a candidate but omits/garbles candidate_id, stricter
  candidate_id prompt/schema language, and optional --system-prompt-file /
  --omit-system-message support for custom Ollama Modelfile workflows.

Typical Linux use:

    python3 grant_ai_batch_worker.py \
      --input-dir /data/irs990_ai/packets \
      --output-dir /data/irs990_ai/decisions \
      --model gemma4:12b \
      --ollama-url http://127.0.0.1:11434/api/chat \
      --parallel-workers 2

The output files are importable by the Windows-side grant_ai_assist script.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import concurrent.futures as futures
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

AI_DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["SELECT_CANDIDATE", "KEEP_REPORTED_EIN", "NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"]},
        "candidate_id": {"type": "string", "description": "Required when decision is SELECT_CANDIDATE. Must match one of the provided candidate_id values exactly."},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1, "description": "Decimal confidence between 0 and 1, not a percent. Use 0.95, not 95 or 100."},
        "confidence_label": {"type": "string", "enum": ["high", "medium", "low", "none"]},
        "reason_codes": {"type": "array", "items": {"type": "string"}},
        "explanation": {
            "type": "string",
            "description": "Brief audit note: one concise sentence, usually under 35 words.",
            "maxLength": 280,
        },
        "needs_human_review": {"type": "boolean"},
    },
    "required": ["decision", "candidate_id", "confidence", "confidence_label", "reason_codes", "explanation", "needs_human_review"],
    "additionalProperties": False,
}

ALLOWED_DECISIONS = {"SELECT_CANDIDATE", "KEEP_REPORTED_EIN", "NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"}


def now_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def clean_text(x: Any) -> str:
    if x is None:
        return ""
    return str(x).strip()


def read_jsonl(path: Path) -> Iterator[Dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig") as fh:
        for line_no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Invalid JSON at {path}:{line_no}: {e}") from e
            if not isinstance(obj, dict):
                raise RuntimeError(f"Non-object JSONL record at {path}:{line_no}")
            yield obj


def packet_signature(packet: Dict[str, Any]) -> str:
    return clean_text(packet.get("signature_hash") or (packet.get("input") or {}).get("grant_recipient_signature", {}).get("signature_hash"))


def packet_input_sha256(input_obj: Dict[str, Any]) -> str:
    encoded = json.dumps(input_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def packet_candidates(packet: Dict[str, Any]) -> List[Dict[str, Any]]:
    inp = packet.get("input") or {}
    cands = inp.get("candidates") or []
    return cands if isinstance(cands, list) else []


def decision_output_path(input_path: Path, output_dir: Path, decision_prefix: str) -> Path:
    stem = input_path.stem
    m = re.search(r"(\d{6,})$", stem)
    if m:
        suffix = m.group(1)
        return output_dir / f"{decision_prefix}_{suffix}.jsonl"
    return output_dir / f"{decision_prefix}_{stem}.jsonl"


def error_output_path(input_path: Path, output_dir: Path) -> Path:
    stem = input_path.stem
    m = re.search(r"(\d{6,})$", stem)
    if m:
        suffix = m.group(1)
        return output_dir / f"errors_{suffix}.jsonl"
    return output_dir / f"errors_{stem}.jsonl"


def existing_decision_inputs(path: Path) -> Dict[str, Optional[str]]:
    seen: Dict[str, Optional[str]] = {}
    if not path.exists():
        return seen
    for obj in read_jsonl(path):
        sig = clean_text(obj.get("signature_hash") or (obj.get("output") or {}).get("signature_hash"))
        if sig:
            digest = obj.get("input_sha256")
            if sig in seen and digest != seen[sig]:
                raise ValueError(f"Conflicting saved packets for {sig} in {path}.")
            seen[sig] = digest
    return seen


def clean_model_content(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    if s.lower().startswith("json\n"):
        s = s[5:].strip()
    # Best effort if the model wraps JSON in explanatory text.
    if not s.startswith("{"):
        m = re.search(r"\{.*\}", s, flags=re.DOTALL)
        if m:
            s = m.group(0)
    return s


def label_for_confidence(conf: float) -> str:
    if conf >= 0.9:
        return "high"
    if conf >= 0.7:
        return "medium"
    if conf > 0:
        return "low"
    return "none"


def normalize_model_output(output: Dict[str, Any], packet: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize local model formatting. Never infer a selection from prose or rank."""
    out = dict(output or {})
    decision = clean_text(out.get("decision")).upper()
    if decision not in ALLOWED_DECISIONS:
        decision = "HUMAN_REVIEW"
        out["reason_codes"] = ["worker_invalid_decision"]
        out["explanation"] = clean_text(out.get("explanation")) or "Worker changed invalid/missing model decision to HUMAN_REVIEW."
        out["needs_human_review"] = True
    out["decision"] = decision

    try:
        conf = float(out.get("confidence"))
    except Exception:
        conf = 0.0 if decision in {"NO_MATCH", "HUMAN_REVIEW", "AMBIGUOUS"} else 0.5
    if isinstance(out.get("confidence"), bool) or not (0 <= conf <= 100):
        conf = 0.0
        out["needs_human_review"] = True
    if conf > 1 and conf <= 100:
        conf = conf / 100.0
    if conf < 0 or conf > 1:
        conf = 0.0
    out["confidence"] = round(conf, 4)
    if not clean_text(out.get("confidence_label")):
        out["confidence_label"] = label_for_confidence(conf)

    rc = out.get("reason_codes")
    if isinstance(rc, str):
        try:
            rc2 = json.loads(rc)
            rc = rc2 if isinstance(rc2, list) else [rc]
        except Exception:
            rc = [r.strip() for r in re.split(r"[,;|]", rc) if r.strip()]
    if not isinstance(rc, list):
        rc = []
    out["reason_codes"] = [clean_text(r) for r in rc if clean_text(r)]

    out["needs_human_review"] = out.get("needs_human_review") is not False

    if "explanation" not in out:
        out["explanation"] = ""
    out["explanation"] = clean_text(out.get("explanation"))

    candidate_ids = {clean_text(c.get("candidate_id")) for c in packet_candidates(packet)}
    candidate_ids.discard("")
    cand_id = clean_text(out.get("candidate_id"))
    if decision == "SELECT_CANDIDATE":
        if cand_id not in candidate_ids:
            out["decision"] = "HUMAN_REVIEW"
            out["candidate_id"] = ""
            out["confidence"] = min(float(out.get("confidence") or 0.5), 0.75)
            out["confidence_label"] = label_for_confidence(out["confidence"])
            out["reason_codes"] = list(out.get("reason_codes") or []) + ["worker_missing_or_invalid_candidate_id"]
            out["explanation"] = (out.get("explanation") or "") + " Worker changed SELECT_CANDIDATE to HUMAN_REVIEW because candidate_id was missing or invalid."
            out["needs_human_review"] = True
        else:
            out["candidate_id"] = cand_id
    else:
        out["candidate_id"] = clean_text(out.get("candidate_id")) if clean_text(out.get("candidate_id")) in candidate_ids else ""

    return out


class CandidateIdRetryNeeded(RuntimeError):
    pass


def default_system_prompt() -> str:
    return """
You are a careful nonprofit identity matching adjudicator.
You receive one grant-recipient record and a candidate list generated by a database.
Your job is to choose the correct candidate when the evidence is strong, not to require absolute certainty.
Return only JSON that follows the provided schema.

CRITICAL OUTPUT RULES:
- Every response MUST include candidate_id.
- If decision is SELECT_CANDIDATE, candidate_id is REQUIRED and must exactly equal one of the provided candidate_id values such as C1, C2, etc.
- If decision is NO_MATCH, AMBIGUOUS, HUMAN_REVIEW, or KEEP_REPORTED_EIN, candidate_id must be an empty string unless a candidate_id is explicitly relevant.
- If you cannot identify the exact candidate_id to select, do NOT use SELECT_CANDIDATE; use HUMAN_REVIEW or AMBIGUOUS.
- Confidence must be a decimal between 0 and 1, for example 0.95. Never return 95 or 100.
- Never invent an EIN or candidate ID.

MATCHING RULES:
- A blank reported EIN is common in grant schedules and is not by itself a reason for ambiguity.
- Legal suffix/noise differences such as INC, FOUNDATION, FUND, THE, LLC, CORP, CO, LTD, ASSOCIATION, punctuation, and spacing are weak evidence and should not block a match when core name plus address/location agree.
- If one candidate has exact name/address/ZIP evidence and no similarly strong alternative, return SELECT_CANDIDATE with high confidence and needs_human_review=false.
- Return AMBIGUOUS or HUMAN_REVIEW when evidence is genuinely conflicting, weak, or there are multiple similarly plausible candidates.
- The fields sample_grantor_name and sample_grantor_ein identify the funder/filer/grantor, NOT the recipient. Do not use a match to sample_grantor_name as evidence that a candidate is the recipient.
- If the recipient name is a placeholder or non-organization label such as Eligible Patients, Various Recipients, Individuals, Scholarship Recipients, or See Schedule/Statement, do not resolve it to the grantor; return NO_MATCH or HUMAN_REVIEW unless there is separate recipient evidence.
- Precision is more important than recall: a wrong EIN is worse than no match, but do not overuse HUMAN_REVIEW for obvious exact matches.

FINAL CHECK BEFORE RESPONDING:
- If decision=SELECT_CANDIDATE, copy the exact candidate_id from the candidate list into candidate_id.
- If candidate_id is missing or invalid, the worker will reject your answer and retry or mark it HUMAN_REVIEW.
""".strip()


def get_system_prompt(args: argparse.Namespace) -> str:
    if getattr(args, "omit_system_message", False):
        return ""
    path = clean_text(getattr(args, "system_prompt_file", ""))
    if path:
        system_msg = Path(path).read_text(encoding="utf-8").strip()
    else:
        system_msg = default_system_prompt()
    max_words = int(getattr(args, "max_explanation_words", 35) or 0)
    if max_words > 0:
        system_msg = (
            system_msg
            + "\n\nEXPLANATION STYLE:\n"
            + f"- Keep explanation to one concise sentence, at most {max_words} words.\n"
            + "- Put compact evidence labels in reason_codes instead of repeating full reasoning in explanation."
        )
    return system_msg


def candidate_id_list_text(packet: Dict[str, Any]) -> str:
    parts: List[str] = []
    for c in packet_candidates(packet):
        cid = clean_text(c.get("candidate_id"))
        ein = clean_text(c.get("ein") or c.get("candidate_ein"))
        name = clean_text(c.get("candidate_name") or c.get("name"))
        if cid:
            parts.append(f"{cid} = EIN {ein}, name {name}")
    return "; ".join(parts)


def build_messages(packet: Dict[str, Any], args: argparse.Namespace, extra_user_instruction: str = "") -> List[Dict[str, str]]:
    input_obj = packet.get("input") or {}
    messages: List[Dict[str, str]] = []
    system_msg = get_system_prompt(args)
    if system_msg:
        messages.append({"role": "system", "content": system_msg})
    user_content = json.dumps(input_obj, ensure_ascii=False, sort_keys=True)
    if extra_user_instruction:
        user_content = (
            user_content
            + "\n\nADDITIONAL WORKER INSTRUCTION:\n"
            + extra_user_instruction.strip()
        )
    messages.append({"role": "user", "content": user_content})
    return messages


def ollama_control(chat_url, route, body=None, timeout=30):
    """Address the native Ollama API on the same server as the worker."""
    url = urllib.parse.urlsplit(chat_url)
    path = url.path.rstrip("/")
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or not path.endswith("/api/chat") or url.query or url.fragment):
        raise ValueError("Model switching requires a native Ollama /api/chat URL")
    request = urllib.request.Request(
        url._replace(path=path.removesuffix("chat") + route).geturl(),
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def unload_ollama_models(chat_url, names, *, target=None, timeout=30):
    """Release only explicitly named models, then verify eviction before inference."""
    def tag(name):
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError("Specify an exact Ollama model name")
        return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"

    def inventory(route):
        models = ollama_control(chat_url, route, timeout=timeout)["models"]
        if not isinstance(models, list):
            raise ValueError("Invalid Ollama model inventory")
        return {tag(m["name"]) for m in models}

    requested = {tag(n) for n in names}
    if not requested:
        return []
    if target is not None:
        if tag(target) in requested:
            raise ValueError("Cannot unload the selected Ollama model before review")
        if tag(target) not in inventory("tags"):
            raise ValueError("Requested Ollama model is not installed. No models were unloaded.")
    selected = sorted(requested & inventory("ps"))
    for model in selected:
        result = ollama_control(chat_url, "generate", {"model": model, "keep_alive": 0, "stream": False}, timeout)
        if result.get("done") is not True:
            raise RuntimeError(f"Ollama did not confirm unload of {model}")
    deadline = time.monotonic() + timeout
    while selected and requested & inventory("ps"):
        if time.monotonic() >= deadline:
            raise RuntimeError("Ollama model still resident. Stop other requests before switching.")
        time.sleep(0.5)
    return selected


def call_ollama(packet: Dict[str, Any], args: argparse.Namespace, extra_user_instruction: str = "") -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "model": args.model,
        "messages": build_messages(packet, args, extra_user_instruction=extra_user_instruction),
        "stream": False,
        "keep_alive": args.keep_alive,
        "think": bool(args.think),
        "options": {
            "temperature": args.temperature,
            "top_p": 0.9,
            "num_ctx": args.num_ctx,
            "num_predict": args.num_predict,
        },
    }
    if args.format_mode == "schema":
        payload["format"] = AI_DECISION_SCHEMA
    elif args.format_mode == "json":
        payload["format"] = "json"
    elif args.format_mode == "none":
        pass
    else:
        raise ValueError(f"Unknown format mode: {args.format_mode}")

    req = urllib.request.Request(
        args.ollama_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=args.timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    msg = data.get("message") or {}
    content = msg.get("content") or data.get("response") or ""
    if not content:
        diag = {k: data.get(k) for k in ("done", "done_reason", "model", "eval_count", "prompt_eval_count") if k in data}
        raise RuntimeError(f"Ollama returned empty message.content; diagnostics={diag}")
    cleaned = clean_model_content(content)
    output = json.loads(cleaned)
    if not isinstance(output, dict):
        raise RuntimeError("Ollama content parsed but was not a JSON object")
    result = normalize_model_output(output, packet)
    usage = getattr(args, "record_usage", None)
    if usage:
        usage(packet_signature(packet), {key: data.get(key) for key in
              ("model", "prompt_eval_count", "eval_count", "total_duration", "load_duration", "done_reason")})
    return result


def should_retry_candidate_id(output: Dict[str, Any]) -> bool:
    if clean_text(output.get("decision")) != "HUMAN_REVIEW":
        return False
    return "worker_missing_or_invalid_candidate_id" in set(output.get("reason_codes") or [])


def call_with_candidate_id_retries(packet: Dict[str, Any], args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    output = call_ollama(packet, args)
    retries_used = 0
    while should_retry_candidate_id(output) and retries_used < max(0, int(args.candidate_id_retries or 0)):
        retries_used += 1
        extra = f"""
Your previous answer tried to SELECT_CANDIDATE but did not provide a valid candidate_id.
Candidate IDs available for this packet are: {candidate_id_list_text(packet)}.
Return JSON only. If you choose SELECT_CANDIDATE, candidate_id MUST be exactly one of those IDs.
If none is strong enough or you are unsure, return HUMAN_REVIEW or AMBIGUOUS with candidate_id as an empty string.
""".strip()
        try:
            retry_output = call_ollama(packet, args, extra_user_instruction=extra)
            output = retry_output
        except Exception:
            # Leave the original safe HUMAN_REVIEW output in place if repair retry fails.
            break
    return output, retries_used


def run_manifest_path(args: argparse.Namespace) -> Path:
    name = clean_text(getattr(args, "run_manifest", "")) or "worker_run_manifest.json"
    return Path(args.output_dir) / name


def run_settings(args: argparse.Namespace) -> Dict[str, Any]:
    if getattr(args, "provider", "ollama") == "codex":
        import grant_codex
        return {
            "provider": "codex", "model": grant_codex.MODEL, "format_mode": "schema",
            "reasoning_effort": args.reasoning_effort or "low", "speed": "standard",
            "groups_per_request": args.groups_per_request,
            "system_sha256": hashlib.sha256((get_system_prompt(args) + "\n" + grant_codex.INSTRUCTIONS).encode()).hexdigest(),
            "schema_sha256": packet_input_sha256(grant_codex.schema(AI_DECISION_SCHEMA)),
            "credit_rates": grant_codex.RATES,
        }
    return {
        "model": args.model,
        "format_mode": args.format_mode,
        "think": bool(args.think),
        "num_ctx": args.num_ctx,
        "num_predict": args.num_predict,
        "temperature": args.temperature,
        "top_p": 0.9,
        "keep_alive": args.keep_alive,
        "timeout": args.timeout,
        "error_retries": int(args.error_retries or 0),
        "retry_backoff_seconds": args.retry_backoff_seconds,
        "retry_backoff_multiplier": args.retry_backoff_multiplier,
        "candidate_id_retries": int(args.candidate_id_retries or 0),
        "max_explanation_words": int(getattr(args, "max_explanation_words", 0) or 0),
        "system_prompt_file": clean_text(getattr(args, "system_prompt_file", "")),
        "omit_system_message": bool(getattr(args, "omit_system_message", False)),
        "write_failures_as_human_review": bool(args.write_failures_as_human_review),
    }


def packet_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_run_manifest(args: argparse.Namespace, files: Sequence[Path]) -> Path:
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = run_manifest_path(args)
    manifest = {
        "format": "grant_ai_worker_run_manifest_v1",
        "created_at": now_stamp(),
        "worker": "grant_ai_batch_worker.py",
        "input_dir": clean_text(args.input_dir),
        "input_file": clean_text(args.input_file),
        "input_pattern": clean_text(args.pattern),
        "decision_prefix": clean_text(args.decision_prefix),
        "parallel_workers": int(args.parallel_workers or 1),
        "settings": run_settings(args),
        "input_files": [p.name for p in files],
    }
    if getattr(args, "provider", "ollama") == "codex":
        manifest["packet_sha256"] = {p.name: packet_file_sha256(p) for p in files}
    if path.exists() and not args.overwrite:
        try:
            existing = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as e:
            raise RuntimeError(f"Existing run manifest is not readable JSON: {path}: {e}") from e
        if not isinstance(existing, dict) or existing.get("settings") != manifest["settings"]:
            raise RuntimeError(
                f"Existing run manifest has different settings: {path}. "
                "Use a fresh output directory or --overwrite to avoid mixed-run provenance."
            )
        if getattr(args, "provider", "ollama") == "codex":
            if existing.get("input_files") != manifest["input_files"] or existing.get("decision_prefix") != manifest["decision_prefix"]:
                raise ValueError("Codex packet set changed. Use a fresh output directory.")
            if existing.get("packet_sha256") != manifest["packet_sha256"]:
                raise ValueError("Packet changed since this Codex review started. Use a fresh output directory.")
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with tmp.open("x", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


def process_one(packet: Dict[str, Any], args: argparse.Namespace) -> Tuple[str, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    sig = packet_signature(packet)
    attempt_errors: List[str] = []
    max_attempts = 1 + max(0, int(args.error_retries or 0))
    for attempt in range(1, max_attempts + 1):
        try:
            output, cid_retries = call_with_candidate_id_retries(packet, args)
            rec = {
                "signature_hash": sig,
                "input_sha256": packet_input_sha256(packet.get("input") or {}),
                "output": output,
                "worker": {
                    "processed_at": now_stamp(),
                    "attempt": attempt,
                    "candidate_id_retries_used": cid_retries,
                },
            }
            return sig, rec, None
        except Exception as e:
            attempt_errors.append(f"attempt {attempt}/{max_attempts}: {type(e).__name__}: {e}")
            if attempt < max_attempts:
                delay = float(args.retry_backoff_seconds or 0) * (float(args.retry_backoff_multiplier or 1.0) ** (attempt - 1))
                if delay > 0:
                    time.sleep(delay)
                continue
            err = {
                "signature_hash": sig,
                "error": attempt_errors[-1],
                "attempt_errors": attempt_errors,
                "attempts": attempt,
                "failed_at": now_stamp(),
            }
            if args.write_failures_as_human_review:
                rec = {
                    "signature_hash": sig,
                    "input_sha256": packet_input_sha256(packet.get("input") or {}),
                    "output": {
                        "decision": "HUMAN_REVIEW",
                        "candidate_id": "",
                        "confidence": 0.0,
                        "confidence_label": "none",
                        "reason_codes": ["worker_ollama_call_failed"],
                        "explanation": err["error"],
                        "needs_human_review": True,
                    },
                    "worker": {
                        "processed_at": now_stamp(),
                        "failure_recorded_as_human_review": True,
                        "attempts": attempt,
                        "attempt_errors": attempt_errors,
                    },
                }
                return sig, rec, err
            return sig, None, err

def iter_packet_files(args: argparse.Namespace) -> List[Path]:
    if args.input_file:
        return [Path(args.input_file)]
    in_dir = Path(args.input_dir)
    return sorted(p for p in in_dir.glob(args.pattern) if p.is_file())


def process_file(input_path: Path, args: argparse.Namespace) -> Tuple[int, int, int]:
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = decision_output_path(input_path, output_dir, args.decision_prefix)
    err_path = error_output_path(input_path, output_dir)

    if args.overwrite:
        out_path.unlink(missing_ok=True)
        err_path.unlink(missing_ok=True)

    codex = getattr(args, "provider", "ollama") == "codex"
    done = existing_decision_inputs(out_path) if args.resume else {}
    seen = set()
    packets = []
    for packet in read_jsonl(input_path):
        sig = packet_signature(packet)
        if codex:
            if not sig or sig in seen or sig != packet["input"]["grant_recipient_signature"]["signature_hash"]:
                raise ValueError("Invalid, duplicated or mismatched grant signature")
            seen.add(sig)
            if sig in done and not done[sig]:
                raise ValueError("Codex resume requires a complete packet fingerprint")
        if not sig:
            continue
        if sig in done:
            if done[sig] is not None and done[sig] != packet_input_sha256(packet.get("input") or {}):
                raise ValueError(f"Packet changed for {sig}. Use a new output directory for this release.")
            continue
        packets.append(packet)
        if args.limit and len(packets) >= args.limit:
            break

    total = len(packets)
    if total == 0:
        print(f"{input_path.name}: nothing to do; existing decisions={len(done):,}", flush=True)
        return 0, 0, 0

    print(f"{input_path.name}: processing {total:,} packets -> {out_path.name} with {args.parallel_workers} worker(s)", flush=True)
    started = time.time()
    if codex:
        import grant_codex
        saved = 0
        with out_path.open("a", encoding="utf-8") as handle:
            def save(batch, rows, rid):
                nonlocal saved
                for packet, output in zip(batch, rows, strict=True):
                    rec = {"signature_hash": packet_signature(packet),
                           "input_sha256": packet_input_sha256(packet["input"]), "output": output,
                           "worker": {"processed_at": now_stamp(), "provider": "codex", "request_id": rid}}
                    handle.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                saved += len(rows)
                print(f"{input_path.name}: {saved}/{total} Codex reviews saved", flush=True)

            grant_codex.run(packets, args, get_system_prompt(args), AI_DECISION_SCHEMA, save)
        if saved != total:
            raise RuntimeError("Incomplete Codex batch")
        return saved, saved, 0
    if getattr(args, "unload_ollama_model", None) and not getattr(args, "_ollama_prepared", False):
        unloaded = unload_ollama_models(args.ollama_url, args.unload_ollama_model, target=args.model)
        print(f"Ollama preflight verified. Unloaded {unloaded}", flush=True)
        args._ollama_prepared = True
    ok_count = err_count = processed = 0
    with out_path.open("a", encoding="utf-8") as out_fh, err_path.open("a", encoding="utf-8") as err_fh:
        if args.parallel_workers <= 1:
            for packet in packets:
                sig, rec, err = process_one(packet, args)
                processed += 1
                if rec is not None:
                    out_fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
                    ok_count += 1
                if err is not None:
                    err_fh.write(json.dumps(err, ensure_ascii=False, sort_keys=True) + "\n")
                    err_count += 1
                    if getattr(args, "stop_on_error", False):
                        raise RuntimeError(f"Adjudication failed for {sig}. See {err_path} and resume this batch after recovery.")
                if processed % args.flush_every == 0:
                    out_fh.flush(); err_fh.flush()
                if processed % args.progress_every == 0:
                    elapsed = max(1.0, time.time() - started)
                    print(f"{input_path.name}: {processed:,}/{total:,} processed; decisions={ok_count:,}; errors={err_count:,}; {processed/elapsed:,.2f}/sec", flush=True)
        else:
            with futures.ThreadPoolExecutor(max_workers=args.parallel_workers) as ex:
                future_map = {ex.submit(process_one, packet, args): packet_signature(packet) for packet in packets}
                for fut in futures.as_completed(future_map):
                    processed += 1
                    try:
                        sig, rec, err = fut.result()
                    except Exception as e:
                        sig = future_map.get(fut, "")
                        rec = None
                        err = {"signature_hash": sig, "error": f"worker_future_error:{type(e).__name__}: {e}", "failed_at": now_stamp()}
                    if rec is not None:
                        out_fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
                        ok_count += 1
                    if err is not None:
                        err_fh.write(json.dumps(err, ensure_ascii=False, sort_keys=True) + "\n")
                        err_count += 1
                    if processed % args.flush_every == 0:
                        out_fh.flush(); err_fh.flush()
                    if processed % args.progress_every == 0:
                        elapsed = max(1.0, time.time() - started)
                        print(f"{input_path.name}: {processed:,}/{total:,} processed; decisions={ok_count:,}; errors={err_count:,}; {processed/elapsed:,.2f}/sec", flush=True)
        out_fh.flush(); err_fh.flush()
    elapsed = max(1.0, time.time() - started)
    print(f"{input_path.name}: complete; decisions={ok_count:,}; errors={err_count:,}; elapsed={elapsed:,.1f}s; rate={processed/elapsed:,.2f}/sec", flush=True)
    return processed, ok_count, err_count


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Adjudicate grant packets with local Ollama or opt-in ChatGPT-signed-in Codex CLI.")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--input-dir", help="Directory containing packet files")
    src.add_argument("--input-file", help="One packet JSONL file")
    p.add_argument("--pattern", default="adjudication_packets_*.jsonl", help="Glob pattern when using --input-dir")
    p.add_argument("--output-dir", required=True, help="Directory to write decisions_*.jsonl and errors_*.jsonl")
    p.add_argument("--decision-prefix", default="decisions")
    p.add_argument("--provider", choices=("ollama", "codex"), default="ollama")
    p.add_argument("--groups-per-request", type=int, default=5, help="Codex only. Independent groups per call")
    p.add_argument("--credit-budget", type=float, help="Estimated Codex credits per output directory")
    p.add_argument("--reasoning-effort", choices=("low", "medium", "high"), help="Codex only. Defaults to low")
    p.add_argument("--model")
    p.add_argument("--ollama-url", default="http://127.0.0.1:11434/api/chat")
    p.add_argument("--unload-ollama-model", action="append", metavar="NAME",
                   help="Before the first pending review, unload this resident model by name. Repeat for others.")
    p.add_argument("--format-mode", choices=["schema", "json", "none"], default="schema")
    p.add_argument("--num-ctx", type=int, default=8192)
    p.add_argument("--num-predict", type=int, default=700)
    p.add_argument("--timeout", type=int, default=180)
    p.add_argument("--temperature", type=float, default=0.0)
    p.add_argument("--keep-alive", default="30m")
    p.add_argument("--error-retries", type=int, default=2, help="Retry transient Ollama/JSON failures this many times before writing to errors_*.jsonl. Default: 2")
    p.add_argument("--retry-backoff-seconds", type=float, default=2.0, help="Initial sleep between error retries. Default: 2.0")
    p.add_argument("--retry-backoff-multiplier", type=float, default=1.5, help="Multiplier for retry backoff. Default: 1.5")
    p.add_argument("--candidate-id-retries", type=int, default=1, help="Retry once when model tries SELECT_CANDIDATE but omits/garbles candidate_id. Default: 1")
    p.add_argument("--system-prompt-file", default="", help="Optional file containing system prompt. If omitted, built-in grant adjudicator prompt is used.")
    p.add_argument("--omit-system-message", action="store_true", help="Do not send a system role message. Use only with a custom Ollama model/Modelfile that already embeds the system prompt.")
    p.add_argument("--max-explanation-words", type=int, default=35, help="Ask the model to keep explanation to this many words. Use 0 to disable the brevity instruction. Default: 35")
    p.add_argument("--run-manifest", default="worker_run_manifest.json", help="Run-level settings manifest written once to --output-dir. Default: worker_run_manifest.json")
    p.add_argument("--think", action="store_true", help="Enable Ollama thinking. Default is off and recommended for this workflow.")
    p.add_argument("--parallel-workers", type=int, default=1)
    p.add_argument("--stop-on-error", action="store_true", help="Stop a sequential worker after a packet exhausts its retries")
    p.add_argument("--limit", type=int, default=None, help="Limit records per input file; mostly for testing")
    p.add_argument("--max-files", type=int, default=None)
    p.add_argument("--resume", action="store_true", default=True, help="Skip signatures already present in the output decision file. Default true.")
    p.add_argument("--no-resume", dest="resume", action="store_false")
    p.add_argument("--overwrite", action="store_true", help="Delete existing output/error files before processing")
    p.add_argument("--write-failures-as-human-review", action="store_true", help="Also write failed calls as HUMAN_REVIEW decisions. Default leaves them in errors only for retry.")
    p.add_argument("--progress-every", type=int, default=25)
    p.add_argument("--flush-every", type=int, default=25)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.provider == "codex":
        import grant_codex
        if args.unload_ollama_model:
            raise ValueError("Ollama unloading is unavailable with --provider codex")
        args.reasoning_effort = args.reasoning_effort or "low"
        grant_codex.options(args.groups_per_request, args.parallel_workers, args.credit_budget, args.reasoning_effort)
        if (args.model not in (None, grant_codex.MODEL) or args.omit_system_message
                or args.write_failures_as_human_review or args.format_mode != "schema"
                or args.overwrite or not args.resume or args.think or args.timeout <= 0):
            raise ValueError("Codex requires Luna, schema mode, explicit instructions and resumable outputs")
        args.model = grant_codex.MODEL
    elif args.reasoning_effort:
        raise ValueError("--reasoning-effort requires --provider codex")
    elif not args.model:
        args.model = "gemma4:12b"
    if args.provider == "ollama" and args.stop_on_error and (args.parallel_workers != 1 or args.write_failures_as_human_review):
        raise ValueError("--stop-on-error requires one worker and retryable error records.")
    files = iter_packet_files(args)
    if args.max_files:
        files = files[: args.max_files]
    if not files:
        print("No packet files found.", file=sys.stderr)
        return 2
    if args.provider == "codex":
        output = Path(args.output_dir)
        output.mkdir(exist_ok=True, parents=True)
        targets = [decision_output_path(p, output, args.decision_prefix) for p in files]
        if (len(set(targets)) != len(targets) or any(p.parent != output for p in targets)
                or args.run_manifest != "worker_run_manifest.json" or not args.decision_prefix.isidentifier()
                or (not run_manifest_path(args).exists() and any(p.exists() for p in targets))):
            raise ValueError("Codex requires distinct, manifest-bound decision files")
        with closing(sqlite3.connect(output / "codex-run.lock", timeout=0)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            grant_codex.prepare_ledger(output, run_manifest_path(args).exists())
            return process_files(args, files)
    return process_files(args, files)


def process_files(args, files):
    manifest_path = write_run_manifest(args, files)
    print(f"Run manifest written to {manifest_path}", flush=True)
    all_processed = all_ok = all_err = 0
    started = time.time()
    for path in files:
        processed, ok, err = process_file(path, args)
        all_processed += processed
        all_ok += ok
        all_err += err
    elapsed = max(1.0, time.time() - started)
    print(f"All files complete: files={len(files):,}; processed={all_processed:,}; decisions={all_ok:,}; errors={all_err:,}; elapsed={elapsed:,.1f}s; overall_rate={all_processed/elapsed:,.2f}/sec", flush=True)
    if args.provider == "codex":
        usage = Path(args.output_dir) / "codex-usage.sqlite"
        if usage.exists():
            with closing(sqlite3.connect(usage.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                total, unknown = db.execute("SELECT sum(estimated_credits),sum(usage_json IS NULL) FROM requests").fetchone()
                print(f"Estimated Codex credits including reservations: {total or 0:.4f}. "
                      f"Unreported requests: {unknown or 0}.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
