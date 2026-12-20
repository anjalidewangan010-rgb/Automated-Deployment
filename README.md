# DeployFlow

**A push-to-deploy GitOps delivery platform for a project-showcase portfolio.**

DeployFlow turns a content change into a verified release: it builds a static portfolio, validates every artifact, packages an immutable image, scans it, publishes it, promotes the tag into a separate manifest repository, reconciles a cluster, and verifies the live release. The project is written in Python and implements the delivery model described in the accompanying SRS (Azure Pipelines → ACR → AKS → ArgoCD) as a **faithful local simulation** that runs without Docker, Azure credentials or a cloud subscription. The real cloud artifacts are included alongside it.

```
commit ──► Build ──► Validate ──► Image ──► Scan ──► Push ──► Promote ──► Reconcile ──► Verify
                                                                  │
                                                                  └── Git commit in the manifest repo
```
Student Name: Anjali Dewangan . B.Tech Computer Science and Engineering . 7th semester
Institute: Bhilai Institute of Technology, Raipur (CSVTU, Bhilai).
Linkdin: https://www.linkedin.com/in/anjali-dewangan-203924266?utm_source=share_via&utm_content=profile&utm_medium=member_android
---

## Why this project is unusual

- **No Docker required locally.** Images are deterministic OCI-style tar layers stored in a local registry with immutable tags and content-addressed digests.
- **The manifest repository is a real Git repository.** Promotion is a commit; rollback is a revert commit. There is no imperative “kubectl deploy” shortcut.
- **Drift is real state, not a mock message.** Scale or delete a live object and the reconciler detects the difference on its next pass, then self-heals or prunes it.
- **The portfolio is generated from one YAML source.** The website and the downloadable PDF résumé cannot drift from each other.
- **Every stage is observable.** A dark delivery console shows the release chain, sync status, registry contents, run logs and an SSE activity feed.
- **Validation mirrors the cloud toolchain.** HTML/link checks, Dockerfile lint, NGINX checks, Kubernetes schema and policy checks, Terraform checks and secret scanning run locally in milliseconds.

---

## Quick start

### Requirements

- Python **3.11+**
- Git on `PATH`
- No Docker, Terraform, Azure CLI or Kubernetes cluster is needed for the local demo

### Run it

```bash
python -m pip install -e ".[dev]"
python -m deployflow init          # create state, bootstrap the manifest repo, build the site
python -m deployflow demo          # deploy once, then serve the portfolio and dashboard
```

Open:

| Surface | URL |
| --- | --- |
| Portfolio | <http://127.0.0.1:8000/> |
| Delivery dashboard | <http://127.0.0.1:8000/dashboard> |
| API reference | <http://127.0.0.1:8000/api/docs> |
| Health probe | <http://127.0.0.1:8000/healthz> |

`demo` runs a full pipeline first, so the portfolio has a live release to serve. Use `--skip-pipeline` to serve the current state, or `--port 8765` to choose another port.

> **First-run note:** the pipeline boots the manifest repository from `deploy/k8s/`, whose Deployment template references the `bootstrap` image. Validation reports this as a **warning** rather than an error so the first pipeline can promote a real tag. The source template is intentionally not rewritten, so this one warning remains visible after promotions.

---

## The pipeline

Each run executes nine ordered stages, with per-stage logs, timings and statuses retained in `.deployflow/runs/`.

| # | Stage | What happens | Failure behaviour |
| --- | --- | --- | --- |
| 1 | **Checkout** | Records commit SHA, branch, author and the immutable tag `<buildId>-<shortSha>` | — |
| 2 | **Build** | Renders Jinja2 templates, fingerprints assets, generates the PDF résumé and `build-info.json` | Build stops |
| 3 | **Validate** | Site, links, Dockerfile, NGINX, Kubernetes, ArgoCD, Terraform, pipeline YAML and secret checks | Run fails before any image exists |
| 4 | **Image** | Creates a deterministic gzip layer and OCI manifest; enforces the 80 MB budget | Run fails, nothing is published |
| 5 | **Scan** | Inspects layer contents for secrets, symlinks and build leakage; Trivy-style gate | Run fails, nothing is published |
| 6 | **Push** | Writes the digest-addressed blob and immutable tag index | Run fails; previous release keeps serving |
| 7 | **Promote** | Commits the new image reference to the manifest repository with source SHA and build ID | Run fails; live state untouched |
| 8 | **Reconcile** | Applies desired state, prunes removed objects, updates cluster status | Failed sync is recorded; previous pods keep serving |
| 9 | **Verify** | Checks release artifact, content marker, sync status and health | Run fails; drift remains visible |

**PR mode** (`--mode pr`) stops after the security scan: nothing is pushed, promoted or deployed. **`--no-deploy`** publishes the image but skips promotion and reconciliation.

---

## Commands

```bash
python -m deployflow init [--no-build]
python -m deployflow build [--output DIR] [--tag TAG]
python -m deployflow validate [--site DIR] [--warnings-as-errors]
python -m deployflow pipeline [--mode ci|pr] [--no-deploy] [--logs]
python -m deployflow deploy [--mode ci|pr] [--logs]
python -m deployflow sync
python -m deployflow status
python -m deployflow registry
python -m deployflow drift [--replicas N | --delete-service]
python -m deployflow rollback [--revision SHA]
python -m deployflow serve [--host H] [--port P]
python -m deployflow demo [--skip-pipeline] [--port P]
python -m deployflow destroy [--yes]
```

Every command accepts `--project DIR`, `--home DIR` and `--json`. Runtime state lives in `.deployflow/` by default and is never committed.

### Example: prove the GitOps loop

```bash
# 1. Deploy two releases so rollback has a target
python -m deployflow pipeline
python -m deployflow pipeline

# 2. Inject drift, observe, then heal
python -m deployflow drift --replicas 5
python -m deployflow status
python -m deployflow sync

# 3. Revert the image tag through Git only
python -m deployflow rollback
python -m deployflow status

# 4. Delete the Service instead of scaling and heal it
python -m deployflow drift --delete-service
python -m deployflow sync
```

The reconciler refuses to roll back to the bootstrap manifest or to a tag that is no longer present in the registry, and explains what to do instead.

---

## What “local simulation” means

The local mode implements the **same contracts** as the cloud architecture, with a smaller, inspectable runtime:

| Cloud component | Local counterpart |
| --- | --- |
| Azure Pipelines | `deployflow/pipeline.py` + CLI + dashboard-triggered runs |
| ACR | Local content-addressed registry (`.deployflow/registry/`), immutable tags |
| AKS | Simulated namespace, Deployment, pods, Service and Ingress (`.deployflow/cluster/state.json`) |
| ArgoCD application controller | `Reconciler` polling loop in `deployflow/gitops.py` |
| ArgoCD UI | `/dashboard` delivery console |
| NGINX | Real NGINX config in `deploy/docker/nginx/`; FastAPI serves the same release tree with matching cache/security headers |
| Azure Storage remote state | `backend.tf.example` (not applied locally) |

The real Dockerfile, Kubernetes manifests, ArgoCD Application, Terraform configuration and Azure pipeline are all committed and validated. They are **not executed** in the local demo because that would require Docker and an Azure subscription. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the boundary.

---

## The two-repository model

```
portfolio (this repo)                         portfolio-manifests (separate Git repo)
├── portfolio/          source + templates    ├── apps/portfolio/deployment.yaml
├── deploy/             Docker/K8s/IaC        ├── apps/portfolio/service.yaml
├── deployflow/         platform code         ├── apps/portfolio/ingress.yaml
├── azure-pipelines.yml CI definition         └── ...
└── tests/                                     ▲
        │                                      │ image-tag commit
        └──────── build/push ──────────────────┘
                                               │
                                     ArgoCD / local reconciler
                                               ▼
                                          AKS cluster
```

Only CI writes the image tag. The application repository never contains cluster credentials. The local manifest repo is created under `.deployflow/manifest-repo` with the same layout (`apps/portfolio/`) and bot identity used in the cloud design.

---

## Repository layout

```text
deployflow/              Python platform
├── sitegen.py           Jinja2 build, hashed assets, build metadata
├── pdfwriter.py         dependency-free one-page résumé PDF
├── pipeline.py          nine-stage orchestrator
├── security.py          local validation and scan gates
├── registry.py          OCI-style immutable local registry
├── manifest_repo.py     Git promotion, revision history and rollback
├── cluster.py           simulated Kubernetes namespace and pods
├── gitops.py            reconciliation, drift detection, self-heal, rollback
├── server.py            FastAPI portfolio + dashboard + JSON API + SSE
├── cli.py               Rich CLI and JSON automation surface
└── templates/ static/   dashboard and API reference UI

portfolio/               content, Jinja2 templates and static assets
deploy/
├── docker/              multi-stage Dockerfile + NGINX config
├── k8s/                 Namespace, ConfigMap, Deployment, Service, Ingress
├── argocd/              declarative Application (auto-sync, prune, self-heal)
└── terraform/           Resource Group, ACR, AKS, AcrPull, outputs

scripts/promote_manifest.py   cloud pipeline promotion helper
azure-pipelines.yml           Azure CI/CD definition
tests/                        42 pytest tests
docs/                         architecture, SRS traceability, viva guide
```

---

## Validation gates

`python -m deployflow validate` runs the same categories that CI enforces:

- **Site:** required sections, one `h1`, title, description, viewport, `lang`, alt text, internal links, CSS assets, custom 404, résumé and build metadata
- **Dockerfile:** multi-stage, pinned base images, non-root user, port 8080, health check, no remote `ADD`, build artifacts copied from the build stage
- **NGINX:** listen 8080, `/healthz`, security headers (including the shared snippet), cache policies, custom 404, `server_tokens off`
- **Kubernetes:** required objects, namespace, two replicas, rolling-update strategy, resource limits, probes, pod/container security contexts, ClusterIP, TLS ingress
- **ArgoCD:** automated sync with `prune` and `selfHeal`, at least ten revisions, `main` tracking
- **Terraform:** required resources, AcrPull assignment, variables, outputs, remote backend, ACR admin disabled
- **Pipeline:** `main` trigger, PR validation, Python build, tests, image build, ACR push, vulnerability scan, manifest promotion, no embedded credentials
- **Secrets:** AWS keys, private keys, GitHub/Azure tokens and generic credential assignments, with placeholder exemptions

The NGINX header checks read the included `security-headers.conf`, so the effective server configuration is validated rather than a duplicated copy.

---

## Tests

```bash
python -m pytest
```

The suite covers site generation and PDF validity, asset fingerprinting, validation gates, registry immutability/determinism, manifest promotion and rollback, drift/self-heal/prune, PR vs CI pipeline behaviour, rollback safety, the HTTP API and CLI JSON output. Tests use isolated temporary state and never touch `.deployflow/`.

---

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `DEPLOYFLOW_PROJECT` | current directory | Root containing `portfolio/` and `deploy/` |
| `DEPLOYFLOW_HOME` | `<project>/.deployflow` | Mutable runtime state |
| `--project` / `--home` | — | Per-command overrides |

Settings such as namespace, app name, registry name and poll interval live in `deployflow/config.py`. Cloud environment values are Terraform variables or Azure pipeline variables; no environment value is duplicated in resource blocks.

---

## Cloud artefacts

The SRS architecture is represented by real files:

- `deploy/terraform/` — Resource Group, ACR, AKS, kubelet `AcrPull` role assignment, remote backend example, outputs and `terraform.tfvars.example`
- `deploy/docker/Dockerfile` — multi-stage build, pinned `nginx:1.27-alpine`, non-root user, port 8080, health check
- `deploy/docker/nginx/` — SPA/static serving, `/healthz`, cache policy and security headers
- `deploy/k8s/` — two-replica Deployment with zero-downtime rolling updates, probes, resource bounds, hardened security context, ClusterIP Service and TLS Ingress
- `deploy/argocd/application.yaml` — automated sync with prune, self-heal, ten-revision history
- `azure-pipelines.yml` — validate → image → Trivy scan → push to ACR → promote manifest commit
- `.github/workflows/ci.yml` — provider-neutral CI that runs the same tests and gates

See [`docs/SRS-TRACEABILITY.md`](docs/SRS-TRACEABILITY.md) for a requirement-by-requirement mapping, including which items are demonstrated locally and which are cloud-only design evidence.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `DeployFlow content is missing` | Run from the repository root or pass `--project`. |
| `Image ... is not present in the local registry` | The manifest points at an unbuilt tag. Run a pipeline, then `sync`. |
| Rollback says no previous release | Deploy at least two successful releases first. |
| Port already in use | `python -m deployflow serve --port 8765` |
| Dashboard looks stale | It polls the API; run `sync` or refresh. SSE events are best-effort. |
| Want a clean slate | `python -m deployflow destroy --yes` (source files are never touched). |

---

## Documentation

- [Architecture and design decisions](docs/ARCHITECTURE.md)
- [SRS traceability matrix](docs/SRS-TRACEABILITY.md)
- [Viva / demonstration guide](docs/VIVA-GUIDE.md)
- API reference: run the app and open `/api/docs`

## Academic context

Built as the implementation of *Automated Deployment Pipeline for a Project Showcase Portfolio* (IEEE 830-style SRS) for **Anjali Dewangan**. The local simulation exists so every functional requirement can be demonstrated live, on a laptop, without consuming Azure student credit or depending on a Docker daemon.
