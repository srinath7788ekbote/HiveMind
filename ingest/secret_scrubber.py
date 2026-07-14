"""
Secret Scrubber — redact secret VALUES from file content before indexing

HiveMind indexes infrastructure repos that may contain plaintext secrets
(K8s secrets, Spring Cloud Config, .tfvars).  Anything indexed lands in
the JSON chunk files, BM25, and ChromaDB — all unencrypted on disk.
This module redacts high-confidence secret values at chunk-creation time
so they never enter the knowledge base.

Design goals (in priority order):
  1. Never break retrieval of legitimate config.  Key NAMES are always
     preserved (``password: [REDACTED:password]`` still matches a search
     for "database password").  References and placeholders are NOT
     redacted: ``${DB_PASS}``, ``{{ .Values.dbPassword }}``,
     ``@Microsoft.KeyVault(...)``, ``vault:...``, secretRef names, etc.
  2. Catch real credential material: private key blocks, cloud provider
     keys, well-known token formats, high-entropy literals assigned to
     sensitive keys.
  3. Stay dependency-free and fast (pure regex, compiled once).

Usage:
    from ingest.secret_scrubber import scrub_text
    clean, findings = scrub_text(raw)   # findings: [{"type": ..., "count": ...}]

Opt-out: per client via ``scrub_secrets: false`` in repos.yaml, or the
HIVEMIND_SCRUB_SECRETS=0 environment variable (checked by callers).
"""

import re

REDACTION_TEMPLATE = "[REDACTED:{kind}]"

# ---------------------------------------------------------------------------
# Placeholder / reference detection — these are NOT secrets, they are
# pointers to secrets, and redacting them would destroy config lineage
# tracing (a core HiveMind feature).
# ---------------------------------------------------------------------------

_PLACEHOLDER_PREFIXES = (
    "${", "{{", "$(", "#{", "<", "((",       # template/interpolation syntaxes
    "@microsoft.keyvault",                    # Azure Key Vault reference
    "vault:", "ref+", "op://", "secretref:",  # Vault / vals / 1Password / k8s
    "projects/",                              # GCP Secret Manager resource name
    "arn:",                                   # AWS ARN reference
    "encrypted:", "enc[",                     # SOPS/ansible-vault style markers
)


def _is_placeholder(value: str) -> bool:
    """True when *value* is a reference/template, not literal secret material."""
    v = value.strip().strip("\"'").lower()
    if not v:
        return True
    if v.startswith(_PLACEHOLDER_PREFIXES):
        return True
    # Bare env-var style reference: $VAR or %VAR%
    if re.fullmatch(r"\$[a-z_][a-z0-9_]*", v) or re.fullmatch(r"%[a-z_][a-z0-9_]*%", v):
        return True
    # Already-masked values ("****", "xxxx", "<redacted>")
    if re.fullmatch(r"[*x#]{4,}", v) or "redact" in v:
        return True
    return False


def _has_entropy(value: str) -> bool:
    """Heuristic: does *value* look like generated credential material?

    Used for medium-signal keys (secret/token/api_key) where the value is
    often a *name* of a secret ("existingSecret: my-app-secret") rather
    than the secret itself.  Requires either a long base64/hex-looking
    string or a mix of 3+ character classes.
    """
    v = value.strip().strip("\"'")
    if len(v) >= 32 and re.fullmatch(r"[A-Za-z0-9+/=_\-]+", v):
        return True
    if len(v) >= 16:
        classes = sum([
            bool(re.search(r"[a-z]", v)),
            bool(re.search(r"[A-Z]", v)),
            bool(re.search(r"[0-9]", v)),
            bool(re.search(r"[^A-Za-z0-9]", v)),
        ])
        return classes >= 3
    return False


# ---------------------------------------------------------------------------
# Pattern definitions
# ---------------------------------------------------------------------------

# Standalone token formats — redact wherever they appear (no key needed).
# These formats are unambiguous credential material.
_STANDALONE_PATTERNS = [
    ("private_key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY( BLOCK)?-----.*?"
        r"-----END [A-Z ]*PRIVATE KEY( BLOCK)?-----",
        re.DOTALL)),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA|A3T[A-Z0-9])[A-Z0-9]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,250}\b")),
    ("harness_pat", re.compile(r"\bpat\.[A-Za-z0-9]{22}\.[A-Za-z0-9]{24}\.[A-Za-z0-9]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("azure_storage_key", re.compile(r"(?<=AccountKey=)[A-Za-z0-9+/=]{40,}")),
    ("url_basic_auth", re.compile(r"(?<=://)([^/\s:@]+):([^@\s/]{6,})(?=@)")),
]

# Key-based assignments.  ``password: <literal>`` — key name is kept,
# only the value is replaced.  Two signal tiers:
#   high:   the key name alone is enough (password, client_secret, ...)
#   medium: value must also look entropic (secret, token, api_key, ...)
#           because these keys frequently hold secret NAMES, not values.
_HIGH_SIGNAL_KEYS = r"(?:pass(?:word|wd)?|pwd|client[_-]?secret|account[_-]?key|secret[_-]?access[_-]?key|private[_-]?key[_-]?data)"
_MEDIUM_SIGNAL_KEYS = r"(?:secret|token|api[_-]?key|apikey|access[_-]?key|auth|credentials?|sas[_-]?token)"

# value = quoted string or bare token up to whitespace/comment
_VALUE = r"(?P<q>[\"']?)(?P<val>[^\"'\s#][^\"'\n#]{5,})(?P=q)"

_KEY_ASSIGN_PATTERNS = [
    ("password_assignment", "high", re.compile(
        rf"(?im)^(?P<prefix>\s*(?:export\s+)?[\"']?[\w.\-]*{_HIGH_SIGNAL_KEYS}[\"']?\s*[:=]\s*){_VALUE}")),
    ("secret_assignment", "medium", re.compile(
        rf"(?im)^(?P<prefix>\s*(?:export\s+)?[\"']?[\w.\-]*{_MEDIUM_SIGNAL_KEYS}[\"']?\s*[:=]\s*){_VALUE}")),
]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def scrub_text(text: str) -> tuple[str, list[dict]]:
    """
    Redact secret values from *text*.

    Returns:
        (scrubbed_text, findings) where findings is a list of
        {"type": <pattern name>, "count": <int>} dicts.  When nothing is
        found the original text object is returned unchanged.
    """
    if not text:
        return text, []

    findings: dict[str, int] = {}
    scrubbed = text

    for kind, pattern in _STANDALONE_PATTERNS:
        def _repl(m, kind=kind):
            findings[kind] = findings.get(kind, 0) + 1
            if kind == "url_basic_auth":
                # keep the username, redact only the password portion
                return f"{m.group(1)}:{REDACTION_TEMPLATE.format(kind=kind)}"
            return REDACTION_TEMPLATE.format(kind=kind)
        scrubbed = pattern.sub(_repl, scrubbed)

    for kind, tier, pattern in _KEY_ASSIGN_PATTERNS:
        def _repl(m, kind=kind, tier=tier):
            value = m.group("val")
            if _is_placeholder(value):
                return m.group(0)
            if "[REDACTED:" in value:
                return m.group(0)  # already handled by a standalone pattern
            if tier == "medium" and not _has_entropy(value):
                return m.group(0)
            findings[kind] = findings.get(kind, 0) + 1
            quote = m.group("q") or ""
            return f"{m.group('prefix')}{quote}{REDACTION_TEMPLATE.format(kind=kind)}{quote}"
        scrubbed = pattern.sub(_repl, scrubbed)

    if not findings:
        return text, []
    return scrubbed, [{"type": k, "count": v} for k, v in sorted(findings.items())]
