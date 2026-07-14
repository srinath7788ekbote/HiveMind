"""
Template-based contextual embedding prefixes (Anthropic's Contextual
Retrieval, LLM-free variant).

Anthropic's published result: prepending a short situating context to
each chunk before embedding cuts retrieval failures by ~49% (67% with
reranking).  Their reference implementation generates the context with
an LLM; HiveMind's structural chunker already records each chunk's
structural role (pipeline stage, Terraform block, Helm section), so the
context can be templated from metadata at zero cost — no LLM, no API,
fully local.

The prefix is used ONLY for embedding (and hashing) at populate time.
The stored document, the JSON chunk files, and BM25 are untouched, and
queries are embedded without any prefix — exactly as in the published
method.

IMPORTANT invariant: the prefix must never include the branch name (or
anything else that differs between branches when file content is
identical).  Branch-delta embedding copies embeddings between branch
collections whenever chunk content matches; a branch-dependent prefix
would silently make those copies wrong.
"""


def build_context_prefix(chunk: dict) -> str:
    """Return a one-sentence situating context derived from chunk metadata.

    Deterministic and branch-independent: identical file content always
    produces the identical prefix, so content-hash based embedding copies
    stay valid.
    """
    meta = chunk.get("metadata") or {}
    file_path = meta.get("file_path") or meta.get("source_file") or "unknown file"
    repo = meta.get("repo", "")
    in_repo = f" in repo {repo}" if repo else ""

    chunk_type = meta.get("chunk_type", "")
    if chunk_type == "harness_stage":
        stage = meta.get("stage_name", "unknown")
        return (f"This chunk is stage '{stage}' of the Harness pipeline "
                f"{file_path}{in_repo}.")
    if chunk_type == "terraform_block":
        block_type = meta.get("block_type", "block")
        block_name = meta.get("block_name", "unknown")
        return (f"This chunk is the Terraform {block_type} '{block_name}' "
                f"defined in {file_path}{in_repo}.")
    if chunk_type == "helm_values_section":
        section = meta.get("section_key", "unknown")
        return (f"This chunk is the '{section}' service section of the Helm "
                f"values file {file_path}{in_repo}.")
    if chunk_type == "yaml_section":
        section = meta.get("section_key", "unknown")
        return (f"This chunk is the top-level '{section}' section of the YAML "
                f"file {file_path}{in_repo}.")

    # Fixed-size fallback chunks — these benefit most, since unlike
    # structural chunks their text carries no file header at all.
    file_type = meta.get("file_type", "")
    of_type = f" {file_type}" if file_type and file_type != "unknown" else ""
    idx = meta.get("chunk_index")
    total = meta.get("total_chunks")
    position = ""
    if isinstance(idx, int) and isinstance(total, int) and total > 0:
        position = f" (part {idx + 1} of {total})"
    return f"This chunk is from the{of_type} file {file_path}{in_repo}{position}."


def build_embed_text(chunk: dict) -> str:
    """Return the text actually embedded in contextual mode: prefix + chunk."""
    return build_context_prefix(chunk) + "\n\n" + chunk.get("text", "")
