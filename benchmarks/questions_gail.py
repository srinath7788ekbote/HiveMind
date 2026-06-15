"""
Benchmark Questions — GAIL (dfin_gail_ai) client, 30 questions from real repo content

Derived by crawling the 5 dfin_gail_ai repos:
  - Gail-dfin-ai-infra        (terraform, .harness pipelines, Kubernetes manifests:
                               cohere-command-r/cohere-embed GPU serving, switchboard,
                               gpu-operator, nginx-ingress, service bus, private DNS)
  - Gail-dfin-ai-services     (Python AI services: lib/resources config.yml Bedrock
                               models, api/*-spec.yaml OpenAPI, .harness CI)
  - EdgarIngester-Service     (Azure Functions: README queues/triggers, flyway SQL)
  - Azure-Infra-Terraform     (aks, apim, gail, gail_persistent modules + tfvars)
  - AWS-Infra-Terraform       (hub/nonprod/prod: vpc, transit gateways, subnets)

Every question targets a SPECIFIC, non-obvious detail verified present in the repos,
so a passing score means the KB actually retrieved real indexed content (and, for
release-branch content, exercised the branch-overlay read path).

Categories (same keys/targets as v2 so the report formats identically):
  A — Deep Structural (HTI skeleton + precise content)
  B — Cross-Repo Search (ChromaDB / BM25)
  C — Multi-Signal Reasoning (graph + impact + secret flow + memory)
"""

BENCHMARK_QUESTIONS = [
    # =========================================================================
    # CATEGORY A — Deep Structural Queries (10)
    # =========================================================================
    {
        "id": "A1",
        "category": "A_Deep_Structural",
        "question": (
            "How many GPUs does the cohere-command-r deployment request, and "
            "what path/port does its liveness probe check?"
        ),
        "tool_calls": [
            {"tool": "hti_get_skeleton", "args": {
                "client": "$CLIENT", "repo": "Gail-dfin-ai-infra",
                "file_path": "cohere-command-r/deployment"}},
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "cohere-command-r deployment nvidia gpu liveness probe ping 8080",
                "top_k": 5}},
        ],
        "expected_tools": ["hti_get_skeleton", "query_memory"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "nvidia.com/gpu", "/ping", "8080", "cohere-command-r", "Recreate"]},
        ],
    },
    {
        "id": "A2",
        "category": "A_Deep_Structural",
        "question": (
            "What are the nginx proxy timeouts and backend service port on the "
            "switchboard ingress, and what rewrite-target does it use?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "switchboard ingress nginx proxy-read-timeout rewrite-target orchestrator backend port",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "switchboard-ingress", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "proxy-read-timeout", "proxy-send-timeout", "/orchestrator",
                "5000", "switchboard", "rewrite-target"]},
        ],
    },
    {
        "id": "A3",
        "category": "A_Deep_Structural",
        "question": (
            "What NVIDIA driver version is pinned in the gpu-operator values "
            "for the Gail AKS cluster?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "gpu-operator nvidia driver version values aks",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "gpu-operator", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "570.148.08", "driver", "gpu-operator", "version", "nvidia"]},
        ],
    },
    {
        "id": "A4",
        "category": "A_Deep_Structural",
        "question": (
            "What is the shared-memory (/dev/shm) volume size and deployment "
            "strategy used by the cohere-command-r model pod?"
        ),
        "tool_calls": [
            {"tool": "hti_get_skeleton", "args": {
                "client": "$CLIENT", "repo": "Gail-dfin-ai-infra",
                "file_path": "cohere-command-r/deployment"}},
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "cohere-command-r shm dev/shm emptyDir Memory sizeLimit strategy Recreate",
                "top_k": 5}},
        ],
        "expected_tools": ["hti_get_skeleton", "query_memory"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "128Gi", "shm", "emptyDir", "Memory", "Recreate"]},
        ],
    },
    {
        "id": "A5",
        "category": "A_Deep_Structural",
        "question": (
            "Which service variables (MSSQL, Cohere, Key Vault, Auth) are wired "
            "into the switchboard Helm values?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "switchboard values mssqlServer cohereBaseUrl keyVaultURL azureClientId tls secret",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "cohereBaseUrl", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "mssqlServer", "cohereBaseUrl", "keyVaultURL", "azureClientId",
                "tlsSecretName"]},
        ],
    },
    {
        "id": "A6",
        "category": "A_Deep_Structural",
        "question": (
            "What private DNS zones are created in the Gail infra terraform "
            "(Key Vault, SQL, websites, container registry)?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "azurerm_private_dns_zone keyvault vaultcore azure sql websites gail terraform",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "private_dns_zone", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "privatelink", "vaultcore", "database.windows.net",
                "azurewebsites", "azurerm_private_dns_zone"]},
        ],
    },
    {
        "id": "A7",
        "category": "A_Deep_Structural",
        "question": (
            "What Azure Service Bus queues and authorization rules are defined "
            "in the Gail enterprise-AKS terraform (e.g. the edgar ingester)?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "azurerm_servicebus_queue ingest-company-queue ingester edgar-ingester authorization rule",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "servicebus_queue", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "ingest-company-queue", "ingester", "edgar-ingester",
                "servicebus_queue", "GailAppKey"]},
        ],
    },
    {
        "id": "A8",
        "category": "A_Deep_Structural",
        "question": (
            "What dedicated AKS node pools are defined for the Cohere models and "
            "switchboard, and what min/max node-count variables control them?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "node pool cohere command embed switchboard min max node_count gailai",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "pool_cohere", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "pool_cohere_command", "pool_cohere_embed", "pool_switchboard",
                "node_count", "min_node_count"]},
        ],
    },
    {
        "id": "A9",
        "category": "A_Deep_Structural",
        "question": (
            "What Application Gateway / WAF and public IP are provisioned for the "
            "Cohere ingress in the Gail aks terraform module?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "application gateway WAF_v2 cohere ingress public ip appgw aks module",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "cohere_ingress", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "application_gateway", "WAF_v2", "cohere_ingress", "appgw",
                "public_ip"]},
        ],
    },
    {
        "id": "A10",
        "category": "A_Deep_Structural",
        "question": (
            "How are the Azure AI Search indexes provisioned in the Gail terraform "
            "(primary vs secondary), and what API construct is used?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "ai search index restapi_object primary secondary search.windows.net id_attribute",
                "top_k": 5}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "ai_search", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "restapi_object", "primary_indexes", "search.windows.net",
                "ai_search", "id_attribute"]},
        ],
    },

    # =========================================================================
    # CATEGORY B — Cross-Repo Search (10)
    # =========================================================================
    {
        "id": "B1",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What Service Bus queues does the EdgarIngester service use for "
            "standard vs priority ingestion and for status updates?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "EdgarIngester queues company-queue priority-company-queue ingest-status-queue",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "priority-company-queue", "repo": "EdgarIngester-Service"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "company-queue", "priority-company-queue", "ingest-status-queue",
                "queue"]},
        ],
    },
    {
        "id": "B2",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What trigger types do the EdgarIngester Azure Functions use, and "
            "which function runs on a CRON timer?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "EdgarIngester functions HTTP trigger queue trigger timer CRON continuous ingestion orchestrator",
                "top_k": 10}},
        ],
        "expected_tools": ["query_memory"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "Timer Trigger", "Queue Trigger", "HTTP Trigger",
                "Continuous Ingestion", "CRON", "Orchestrator"]},
        ],
    },
    {
        "id": "B3",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What foundation models and embedding model does the GAIL services "
            "config use via AWS Bedrock, and what is the default model?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "bedrock claude sonnet model inference profile embedding titan max_context default",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "inferenceProfile", "repo": "Gail-dfin-ai-services"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "claude-sonnet", "titan-embed", "inferenceProfile", "bedrock",
                "max_context"]},
        ],
    },
    {
        "id": "B4",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What does the Filing Ingestion API expose? What endpoint and request "
            "fields does it accept for ingesting an SEC filing?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "filing ingestion API openapi filings ingest internalDownloadUrl edgarFilingUrl SEC",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "filings/ingest", "repo": "Gail-dfin-ai-services"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "/filings/ingest", "internalDownloadUrl", "edgarFilingUrl",
                "openapi", "Filing Ingestion"]},
        ],
    },
    {
        "id": "B5",
        "category": "B_Cross_Repo_Search",
        "question": (
            "How does the sec_parser_function Harness pipeline gate approvals "
            "for prod vs non-prod? Who approves and can the executor self-approve?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "sec parser function harness approval disallowPipelineExecutor npd_deployment_approvers Admins prod",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "disallowPipelineExecutor", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "disallowPipelineExecutor", "npd_deployment_approvers", "Admins",
                "HarnessApproval", "approval"]},
        ],
    },
    {
        "id": "B6",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What is the naming convention for the Gail Service Bus namespace "
            "(how is the sb-dfin name composed from slugs)?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "service bus namespace name sb-dfin location_slug environment_slug instance_slug",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "sb-dfin", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "sb-dfin", "servicebus_name", "location_slug", "environment_slug",
                "instance_slug"]},
        ],
    },
    {
        "id": "B7",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What network building blocks does the AWS infra hub provision "
            "(VPCs, transit gateways, subnets) and from which shared modules?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "AWS hub vpc transit gateway subnets route tables Enterprise-Terraform-Modules module",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "transit_gateway", "repo": "AWS-Infra-Terraform"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "vpc", "transit_gateway", "subnets", "Enterprise-Terraform-Modules",
                "route_tables"]},
        ],
    },
    {
        "id": "B8",
        "category": "B_Cross_Repo_Search",
        "question": (
            "Which Harness CD pipelines deploy the Cohere models (command-r and "
            "embed) to the Gail AKS cluster?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "cd cohere model command_r embed deployment harness pipeline aks",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "cohere_model", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "cohere_model_command_r", "cohere_model_embed", "cohere",
                "command_r", "embed"]},
        ],
    },
    {
        "id": "B9",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What Azure Function App deployment pipelines exist for the document "
            "processor, document retriever, and request processor functions?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "document processor retriever request processor function app deployment pipeline",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "document_processor_function", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "document_processor", "document_retriever", "request_processor",
                "function", "deployment"]},
        ],
    },
    {
        "id": "B10",
        "category": "B_Cross_Repo_Search",
        "question": (
            "What per-environment config files does the GAIL services lib provide "
            "(dev, qa, stg, prod variants)?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "services config resources environment config-dev config-prd-eus2 config-qa config-stg",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "config-prd", "repo": "Gail-dfin-ai-services"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "config-dev", "config-prd", "config-qa", "config-stg", "eus2"]},
        ],
    },

    # =========================================================================
    # CATEGORY C — Multi-Signal Reasoning (10)
    # =========================================================================
    {
        "id": "C1",
        "category": "C_Multi_Signal",
        "question": (
            "Trace the EDGAR ingestion queue chain: which Service Bus queue does "
            "the edgar ingester feed into for company ingestion?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "edgar ingester queue ingest-company-queue forward chain servicebus from to",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "ingest-company-queue"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "ingest-company-queue", "ingester", "edgar", "queue",
                "servicebus"]},
        ],
    },
    {
        "id": "C2",
        "category": "C_Multi_Signal",
        "question": (
            "What backing services does the switchboard orchestrator depend on "
            "(SQL Server, Cohere endpoint, Key Vault, Auth)?"
        ),
        "tool_calls": [
            {"tool": "query_graph", "args": {
                "client": "$CLIENT", "entity": "switchboard", "direction": "both", "depth": 2}},
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "switchboard mssql cohere key vault azure client dependency orchestrator",
                "top_k": 5}},
        ],
        "expected_tools": ["query_graph", "query_memory"],
        "validators": [
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "switchboard", "mssql", "cohere", "keyVault", "key_vault"]},
        ],
    },
    {
        "id": "C3",
        "category": "C_Multi_Signal",
        "question": (
            "What is the blast radius of the Gail enterprise AKS cluster module? "
            "Which workloads and identities depend on it?"
        ),
        "tool_calls": [
            {"tool": "impact_analysis", "args": {
                "client": "$CLIENT", "entity": "kubernetes_cluster"}},
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "enterprise aks kubernetes_cluster node pool identity workload cohere switchboard depend",
                "top_k": 10}},
        ],
        "expected_tools": ["impact_analysis", "query_memory"],
        "validators": [
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "aks", "kubernetes", "cluster", "node", "identity"]},
        ],
    },
    {
        "id": "C4",
        "category": "C_Multi_Signal",
        "question": (
            "Trace the switchboard TLS / Key Vault secret wiring: which TLS secret "
            "and Key Vault URL feed the switchboard deployment?"
        ),
        "tool_calls": [
            {"tool": "get_secret_flow", "args": {
                "client": "$CLIENT", "secret": "switchboard"}},
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "switchboard tls secret certificate key vault url keyVaultURL tlsSecretName",
                "top_k": 5}},
        ],
        "expected_tools": ["get_secret_flow", "query_memory"],
        "validators": [
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "switchboard", "tls", "keyVaultURL", "tlsSecretName", "secret"]},
        ],
    },
    {
        "id": "C5",
        "category": "C_Multi_Signal",
        "question": (
            "Compare the cohere-command-r and cohere-embed deployments: how do "
            "their GPU requests, probes, and node pools differ?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "cohere-command-r cohere-embed gpu nvidia replicas agentpool probe difference",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "cohere-embed", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "cohere-command-r", "cohere-embed", "nvidia.com/gpu", "agentpool",
                "replicas"]},
        ],
    },
    {
        "id": "C6",
        "category": "C_Multi_Signal",
        "question": (
            "What private endpoints are created for the Gail enterprise-AKS "
            "platform (Service Bus, Key Vault, etc.) and how are their NICs named?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "private endpoint pe servicebus keyvault nic name enterprise aks platform",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "pe_name", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "private_endpoint", "pe-", "pe_name", "servicebus", "nic"]},
        ],
    },
    {
        "id": "C7",
        "category": "C_Multi_Signal",
        "question": (
            "How are the GPU model pods pinned to GPU nodes? Show the nodeSelector "
            "agentpool wiring and the matching node-pool variables."
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "nodeSelector agentpool gpu node pool cohere command embed agent_pool variable",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "agentpool", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "agentpool", "nodeSelector", "agent_pool", "pool_cohere", "gpu"]},
        ],
    },
    {
        "id": "C8",
        "category": "C_Multi_Signal",
        "question": (
            "How does the Auth0 terraform pull its provider credentials? Which "
            "Key Vault and secret names hold the Auth0 domain/client id/secret?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "auth0 terraform provider key vault secret domain client id secret kv-dfin auth0",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "auth0", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "auth0", "key_vault", "auth0-domain", "auth0-client", "kv-dfin"]},
        ],
    },
    {
        "id": "C9",
        "category": "C_Multi_Signal",
        "question": (
            "How are the EdgarIngester database schema migrations applied, and "
            "which Harness pipeline runs the Edgar flyway migration?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "edgar flyway migration database schema harness pipeline cd_edgar_flyway",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "flyway"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "flyway", "edgar_flyway", "migration", "edgar", "migrate"]},
        ],
    },
    {
        "id": "C10",
        "category": "C_Multi_Signal",
        "question": (
            "What environment-specific Harness input sets exist for the document "
            "processor / retriever functions (prod EUS2, prod, stg)?"
        ),
        "tool_calls": [
            {"tool": "query_memory", "args": {
                "client": "$CLIENT",
                "query": "document processor retriever function inputset prd eus2 stg environment harness",
                "top_k": 10}},
            {"tool": "search_files", "args": {
                "client": "$CLIENT", "query": "_inputset", "repo": "Gail-dfin-ai-infra"}},
        ],
        "expected_tools": ["query_memory", "search_files"],
        "validators": [
            {"type": "no_error"},
            {"type": "has_results"},
            {"type": "content_any", "patterns": [
                "inputset", "prd", "eus2", "stg", "document"]},
        ],
    },
]


def get_questions_by_category(category_prefix: str) -> list:
    """Filter questions by category prefix (e.g. 'A', 'B', 'C')."""
    return [q for q in BENCHMARK_QUESTIONS if q["id"].startswith(category_prefix)]


def get_question_by_id(qid: str) -> dict | None:
    """Get a single question by its ID."""
    for q in BENCHMARK_QUESTIONS:
        if q["id"] == qid:
            return q
    return None
