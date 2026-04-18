#!/usr/bin/env python3
"""
Caveman Memory Compression Orchestrator

Usage:
    python scripts/compress.py <filepath>
"""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List

OUTER_FENCE_REGEX = re.compile(
    r"\A\s*(`{3,}|~{3,})[^\n]*\n(.*)\n\1\s*\Z", re.DOTALL
)

# Filenames and paths that almost certainly hold secrets or PII. Compressing
# them may ship raw bytes to an external LLM backend. detect.py already skips
# .env by extension, but credentials.md / secrets.txt / ~/.aws/credentials
# would slip through the natural-language filter. This is a hard refuse before
# read.
SENSITIVE_BASENAME_REGEX = re.compile(
    r"(?ix)^("
    r"\.env(\..+)?"
    r"|\.netrc"
    r"|credentials(\..+)?"
    r"|secrets?(\..+)?"
    r"|passwords?(\..+)?"
    r"|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?"
    r"|authorized_keys"
    r"|known_hosts"
    r"|.*\.(pem|key|p12|pfx|crt|cer|jks|keystore|asc|gpg)"
    r")$"
)

SENSITIVE_PATH_COMPONENTS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})

SENSITIVE_NAME_TOKENS = (
    "secret", "credential", "password", "passwd",
    "apikey", "accesskey", "token", "privatekey",
)


def is_sensitive_path(filepath: Path) -> bool:
    """Heuristic denylist for files that must never be shipped to an LLM backend."""
    name = filepath.name
    if SENSITIVE_BASENAME_REGEX.match(name):
        return True
    lowered_parts = {p.lower() for p in filepath.parts}
    if lowered_parts & SENSITIVE_PATH_COMPONENTS:
        return True
    # Normalize separators so "api-key" and "api_key" both match "apikey".
    lower = re.sub(r"[_\-\s.]", "", name.lower())
    return any(tok in lower for tok in SENSITIVE_NAME_TOKENS)


def strip_llm_wrapper(text: str) -> str:
    """Strip outer ```markdown ... ``` fence when it wraps the entire output."""
    m = OUTER_FENCE_REGEX.match(text)
    if m:
        return m.group(2)
    return text

from .detect import should_compress
from .validate import validate

MAX_RETRIES = 2
PROVIDER_CLAUDE = "claude"
PROVIDER_CODEX = "codex"
CODEX_ENV_VARS = ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_MANAGED_BY_NPM")


# ---------- LLM Calls ----------


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def running_in_codex() -> bool:
    return any(os.environ.get(name) for name in CODEX_ENV_VARS)


def provider_name(provider: str) -> str:
    if provider == PROVIDER_CODEX:
        return "Codex"
    return "Claude"


def select_provider() -> str:
    provider = os.environ.get("CAVEMAN_PROVIDER", "").strip().lower()
    if provider:
        if provider not in {PROVIDER_CLAUDE, PROVIDER_CODEX}:
            raise ValueError("Invalid CAVEMAN_PROVIDER. Use `codex` or `claude`.")
        if provider == PROVIDER_CODEX and not command_exists("codex"):
            raise RuntimeError("`codex` CLI not found on PATH.")
        if provider == PROVIDER_CLAUDE and not (
            os.environ.get("ANTHROPIC_API_KEY") or command_exists("claude")
        ):
            raise RuntimeError(
                "Claude backend unavailable. Set ANTHROPIC_API_KEY or install `claude`."
            )
        return provider

    if running_in_codex() and command_exists("codex"):
        return PROVIDER_CODEX
    if os.environ.get("ANTHROPIC_API_KEY"):
        return PROVIDER_CLAUDE
    if command_exists("claude") and not running_in_codex():
        return PROVIDER_CLAUDE
    if command_exists("codex"):
        return PROVIDER_CODEX
    if command_exists("claude"):
        return PROVIDER_CLAUDE

    raise RuntimeError(
        "No supported backend found. Install `codex` or `claude`, "
        "or set CAVEMAN_PROVIDER to an available backend."
    )


def call_codex(prompt: str) -> str:
    output_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="caveman-compress-",
            suffix=".txt",
            delete=False,
        ) as tmp:
            output_path = Path(tmp.name)

        cmd = ["codex", "exec"]
        model = os.environ.get("CAVEMAN_MODEL")
        if model:
            cmd.extend(["-m", model])
        cmd.extend([
            "--color",
            "never",
            "--skip-git-repo-check",
            "--ephemeral",
            "-s",
            "read-only",
            "-o",
            str(output_path),
            "-",
        ])

        subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            check=True,
        )

        text = output_path.read_text(errors="ignore").strip()
        if not text:
            raise RuntimeError("Codex call returned empty output.")
        return strip_llm_wrapper(text)
    except subprocess.CalledProcessError as e:
        msg = e.stderr.strip() or e.stdout.strip() or str(e)
        raise RuntimeError(f"Codex call failed:\n{msg}")
    finally:
        if output_path is not None:
            output_path.unlink(missing_ok=True)


def call_claude(prompt: str) -> str:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        try:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
            msg = client.messages.create(
                model=os.environ.get("CAVEMAN_MODEL", "claude-sonnet-4-5"),
                max_tokens=8192,
                messages=[{"role": "user", "content": prompt}],
            )
            return strip_llm_wrapper(msg.content[0].text.strip())
        except ImportError:
            pass  # anthropic not installed, fall back to CLI
    # Fallback: use claude CLI (handles desktop auth)
    try:
        cmd = ["claude", "--print"]
        model = os.environ.get("CAVEMAN_MODEL")
        if model:
            cmd.extend(["--model", model])
        result = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            check=True,
        )
        return strip_llm_wrapper(result.stdout.strip())
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Claude call failed:\n{e.stderr}")


def call_llm(provider: str, prompt: str) -> str:
    if provider == PROVIDER_CODEX:
        return call_codex(prompt)
    if provider == PROVIDER_CLAUDE:
        return call_claude(prompt)
    raise ValueError(f"Unknown provider: {provider}")


def build_compress_prompt(original: str) -> str:
    return f"""
Compress this markdown into caveman format.

STRICT RULES:
- Do NOT modify anything inside ``` code blocks
- Do NOT modify anything inside inline backticks
- Preserve ALL URLs exactly
- Preserve ALL headings exactly
- Preserve file paths and commands
- Return ONLY the compressed markdown body — do NOT wrap the entire output in a ```markdown fence or any other fence. Inner code blocks from the original stay as-is; do not add a new outer fence around the whole file.

Only compress natural language.

TEXT:
{original}
"""


def build_fix_prompt(original: str, compressed: str, errors: List[str]) -> str:
    errors_str = "\n".join(f"- {e}" for e in errors)
    return f"""You are fixing a caveman-compressed markdown file. Specific validation errors were found.

CRITICAL RULES:
- DO NOT recompress or rephrase the file
- ONLY fix the listed errors — leave everything else exactly as-is
- The ORIGINAL is provided as reference only (to restore missing content)
- Preserve caveman style in all untouched sections

ERRORS TO FIX:
{errors_str}

HOW TO FIX:
- Missing URL: find it in ORIGINAL, restore it exactly where it belongs in COMPRESSED
- Code block mismatch: find the exact code block in ORIGINAL, restore it in COMPRESSED
- Heading mismatch: restore the exact heading text from ORIGINAL into COMPRESSED
- Do not touch any section not mentioned in the errors

ORIGINAL (reference only):
{original}

COMPRESSED (fix this):
{compressed}

Return ONLY the fixed compressed file. No explanation.
"""


# ---------- Core Logic ----------


def compress_file(filepath: Path) -> bool:
    # Resolve and validate path
    filepath = filepath.resolve()
    provider = select_provider()
    MAX_FILE_SIZE = 500_000  # 500KB
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")
    if filepath.stat().st_size > MAX_FILE_SIZE:
        raise ValueError(f"File too large to compress safely (max 500KB): {filepath}")

    # Refuse files that look like they contain secrets or PII. Compressing ships
    # raw bytes to selected LLM backend, so we fail loudly rather than silently
    # exfiltrate credentials or keys. Override is intentional: user must rename
    # file if heuristic is wrong.
    if is_sensitive_path(filepath):
        raise ValueError(
            f"Refusing to compress {filepath}: filename looks sensitive "
            "(credentials, keys, secrets, or known private paths). "
            f"Compression sends file contents to {provider_name(provider)}. "
            "Rename the file if this is a false positive."
        )

    print(f"Processing: {filepath}")
    print(f"Using provider: {provider_name(provider)}")

    if not should_compress(filepath):
        print("Skipping (not natural language)")
        return False

    original_text = filepath.read_text(errors="ignore")
    backup_path = filepath.with_name(filepath.stem + ".original.md")

    # Check if backup already exists to prevent accidental overwriting
    if backup_path.exists():
        print(f"⚠️ Backup file already exists: {backup_path}")
        print("The original backup may contain important content.")
        print("Aborting to prevent data loss. Please remove or rename the backup file if you want to proceed.")
        return False

    # Step 1: Compress
    print(f"Compressing with {provider_name(provider)}...")
    compressed = call_llm(provider, build_compress_prompt(original_text))

    # Save original as backup, write compressed to original path
    backup_path.write_text(original_text)
    filepath.write_text(compressed)

    # Step 2: Validate + Retry
    for attempt in range(MAX_RETRIES):
        print(f"\nValidation attempt {attempt + 1}")

        result = validate(backup_path, filepath)

        if result.is_valid:
            print("Validation passed")
            break

        print("❌ Validation failed:")
        for err in result.errors:
            print(f"   - {err}")

        if attempt == MAX_RETRIES - 1:
            # Restore original on failure
            filepath.write_text(original_text)
            backup_path.unlink(missing_ok=True)
            print("❌ Failed after retries — original restored")
            return False

        print(f"Fixing with {provider_name(provider)}...")
        compressed = call_llm(
            provider,
            build_fix_prompt(original_text, compressed, result.errors)
        )
        filepath.write_text(compressed)

    return True
