"""
Tests for ingest/secret_scrubber.py — redaction of secret values at
ingest time.

Validates:
    - real credential material is redacted (PEM keys, cloud tokens,
      plaintext password assignments, JWTs, basic-auth URLs)
    - secret REFERENCES and placeholders are preserved (${VAR},
      {{ .Values.x }}, Key Vault URIs, secretRef names) so config
      lineage tracing keeps working
    - key names always survive redaction (retrieval by key still works)
    - clean content passes through unchanged (same object, no copy)
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.secret_scrubber import scrub_text


class TestStandalonePatterns(unittest.TestCase):
    def test_private_key_block_redacted(self):
        text = (
            "tls:\n  key: |\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEpAIBAAKCAQEA7pXW1x2vGaJm\nQIDAQAB\n"
            "-----END RSA PRIVATE KEY-----\n"
        )
        out, findings = scrub_text(text)
        self.assertNotIn("MIIEpAIBAAKCAQEA", out)
        self.assertIn("[REDACTED:private_key]", out)
        self.assertEqual(findings[0]["type"], "private_key")

    def test_aws_access_key_id_redacted(self):
        out, findings = scrub_text("aws_key = AKIAIOSFODNN7EXAMPLE")
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", out)
        self.assertTrue(any(f["type"] == "aws_access_key_id" for f in findings))

    def test_github_token_redacted(self):
        out, _ = scrub_text("token: ghp_" + "a1B2" * 9 + "xyzw")
        self.assertIn("[REDACTED:github_token]", out)

    def test_slack_token_redacted(self):
        out, _ = scrub_text("SLACK_HOOK=xoxb-123456789012-abcdefghijkl")
        self.assertIn("[REDACTED:slack_token]", out)

    def test_jwt_redacted(self):
        jwt = ("eyJhbGciOiJIUzI1NiJ9."
               "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
               "dQw4w9WgXcQ_signature01")
        out, _ = scrub_text(f"auth header uses {jwt} for calls")
        self.assertIn("[REDACTED:jwt]", out)
        self.assertNotIn("dQw4w9WgXcQ_signature01", out)

    def test_azure_storage_account_key_redacted(self):
        conn = ("DefaultEndpointsProtocol=https;AccountName=st01;"
                "AccountKey=" + "Zm9v" * 15 + "==;EndpointSuffix=core.windows.net")
        out, _ = scrub_text(conn)
        self.assertIn("AccountKey=[REDACTED:azure_storage_key]", out)
        self.assertIn("AccountName=st01", out)  # non-secret parts survive

    def test_url_basic_auth_password_redacted_username_kept(self):
        out, _ = scrub_text("db_url: postgres://svc_user:S3cretPW99@db01:5432/app")
        self.assertIn("svc_user:[REDACTED:url_basic_auth]@db01", out)
        self.assertNotIn("S3cretPW99", out)


class TestKeyAssignments(unittest.TestCase):
    def test_plain_password_redacted_key_kept(self):
        out, findings = scrub_text("db:\n  password: hunter2secret\n  host: db01\n")
        self.assertIn("password: [REDACTED:password_assignment]", out)
        self.assertIn("host: db01", out)
        self.assertNotIn("hunter2secret", out)
        self.assertTrue(findings)

    def test_quoted_password_keeps_quotes(self):
        out, _ = scrub_text('spring.datasource.password = "Pr0d-DB-P@ss!"')
        self.assertIn('"[REDACTED:password_assignment]"', out)

    def test_client_secret_redacted(self):
        out, _ = scrub_text("AZURE_CLIENT_SECRET=q8s7Blx2.mPz-4vNwY1cD5eF6gH7iJ8k")
        self.assertNotIn("q8s7Blx2", out)

    def test_entropic_api_key_redacted(self):
        out, _ = scrub_text("api_key: 9f8A7b6C5d4E3f2G1h0IjKlMnOpQrStU")
        self.assertIn("api_key: [REDACTED:secret_assignment]", out)

    def test_secret_name_reference_preserved(self):
        # Common Helm pattern: value is the NAME of a k8s secret, not a secret
        text = "existingSecret: my-app-db-secret\n"
        out, findings = scrub_text(text)
        self.assertEqual(out, text)
        self.assertEqual(findings, [])

    def test_short_token_name_preserved(self):
        out, findings = scrub_text("tokenSecretName: harness-token\n")
        self.assertEqual(findings, [])
        self.assertIn("harness-token", out)


class TestPlaceholdersPreserved(unittest.TestCase):
    def test_env_var_placeholder_preserved(self):
        for line in (
            "password: ${DB_PASSWORD}",
            "password: $DB_PASSWORD",
            "password: {{ .Values.db.password }}",
            "password: <path:secret/data/db#password>",
            "client_secret: $(ClientSecret)",
        ):
            out, findings = scrub_text(line)
            self.assertEqual(out, line, f"placeholder was mangled: {line}")
            self.assertEqual(findings, [])

    def test_keyvault_reference_preserved(self):
        line = ("password: @Microsoft.KeyVault(SecretUri=https://"
                "kv-prod.vault.azure.net/secrets/db-pass/)")
        out, findings = scrub_text(line)
        self.assertEqual(out, line)
        self.assertEqual(findings, [])

    def test_already_masked_value_preserved(self):
        out, findings = scrub_text("password: ********")
        self.assertEqual(findings, [])


class TestCleanContent(unittest.TestCase):
    def test_clean_yaml_returned_unchanged(self):
        text = (
            "service:\n  name: tagging-service\n  replicas: 3\n"
            "  image: registry.io/tagging:1.2.3\n"
            "resources:\n  limits:\n    memory: 512Mi\n"
        )
        out, findings = scrub_text(text)
        self.assertIs(out, text)  # same object — zero-copy fast path
        self.assertEqual(findings, [])

    def test_terraform_secret_reference_preserved(self):
        text = (
            'resource "azurerm_key_vault_secret" "db" {\n'
            '  name         = "db-password"\n'
            '  key_vault_id = azurerm_key_vault.main.id\n'
            "}\n"
        )
        out, findings = scrub_text(text)
        self.assertEqual(findings, [])
        self.assertIn("db-password", out)

    def test_empty_text(self):
        out, findings = scrub_text("")
        self.assertEqual(out, "")
        self.assertEqual(findings, [])


class TestChunkPipelineIntegration(unittest.TestCase):
    def test_file_to_chunks_scrubs_by_default(self):
        import tempfile
        from ingest.embed_chunks import _file_to_chunks

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            f = repo / "app.yaml"
            f.write_text(
                "db:\n  password: SuperSecret123!\n  host: db01\n",
                encoding="utf-8",
            )
            chunks = _file_to_chunks(str(f), str(repo), branch="main")
            joined = " ".join(c["text"] for c in chunks)
            self.assertNotIn("SuperSecret123!", joined)
            self.assertIn("db01", joined)

    def test_file_to_chunks_scrub_can_be_disabled(self):
        import tempfile
        from ingest.embed_chunks import _file_to_chunks

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            f = repo / "app.yaml"
            f.write_text(
                "db:\n  password: SuperSecret123!\n", encoding="utf-8"
            )
            chunks = _file_to_chunks(str(f), str(repo), branch="main",
                                     scrub_secrets=False)
            joined = " ".join(c["text"] for c in chunks)
            self.assertIn("SuperSecret123!", joined)


if __name__ == "__main__":
    unittest.main()
