"""Deterministic, dependency-free validation gates.

These mirror the spirit of hadolint, kubeconform, Trivy, gitleaks and the
link checker used by the cloud pipeline.  They run locally in milliseconds and
fail the pipeline on the same categories of defects.
"""

from __future__ import annotations

import re
import tarfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

from .config import Settings
from .registry import ImageArtifact
from .utils import iter_files, read_yaml_all

TEXT_SUFFIXES = {
    ".html",
    ".css",
    ".js",
    ".json",
    ".yaml",
    ".yml",
    ".tf",
    ".md",
    ".txt",
    ".svg",
    ".sh",
    ".py",
    ".toml",
    ".ini",
    ".conf",
    ".j2",
}


@dataclass(slots=True)
class Finding:
    severity: str  # "error" | "warning" | "info"
    rule: str
    message: str
    path: str = ""
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "rule": self.rule,
            "message": self.message,
            "path": self.path,
            "line": self.line,
        }

    def __str__(self) -> str:
        location = self.path
        if self.line:
            location += f":{self.line}"
        return f"[{self.severity.upper()}] {self.rule}: {self.message}" + (f" ({location})" if location else "")


@dataclass(slots=True)
class ValidationReport:
    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [item for item in self.findings if item.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [item for item in self.findings if item.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, severity: str, rule: str, message: str, path: str = "", line: int | None = None) -> None:
        self.findings.append(Finding(severity, rule, message, path, line))

    def extend(self, items: Iterable[Finding]) -> None:
        self.findings.extend(items)

    def summary(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "findings": [item.to_dict() for item in self.findings],
        }


# ---------------------------------------------------------------------------
# HTML / links
# ---------------------------------------------------------------------------
class _HTMLExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.images: list[dict[str, str]] = []
        self.links: list[str] = []
        self.scripts: list[str] = []
        self.stylesheets: list[str] = []
        self.sections: set[str] = set()
        self.h1 = 0
        self.title = ""
        self._in_title = False
        self.html_lang = ""
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        self.tags.append((tag, attributes))
        if "id" in attributes:
            self.ids.add(attributes["id"])
        if tag == "html":
            self.html_lang = attributes.get("lang", "")
        if tag == "section" and "id" in attributes:
            self.sections.add(attributes["id"])
        if tag == "img":
            self.images.append(attributes)
        if tag == "a" and "href" in attributes:
            self.links.append(attributes["href"])
        if tag == "link" and "href" in attributes:
            self.links.append(attributes["href"])
            if attributes.get("rel") == "stylesheet":
                self.stylesheets.append(attributes["href"])
        if tag == "script" and "src" in attributes:
            self.scripts.append(attributes["src"])
        if tag == "h1":
            self.h1 += 1
        if tag == "title":
            self._in_title = True
        if tag == "meta":
            name = attributes.get("name", "")
            if name:
                self.meta[name] = attributes.get("content", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data


def _parse_html(path: Path) -> _HTMLExtractor:
    parser = _HTMLExtractor()
    parser.feed(path.read_text(encoding="utf-8", errors="replace"))
    parser.close()
    return parser


def _is_external(url: str) -> bool:
    return url.startswith(("http://", "https://", "//", "mailto:", "tel:", "data:", "javascript:"))


def _target_for(url: str, base_file: Path, dist_dir: Path) -> Path | None:
    if not url or url.startswith("#") or _is_external(url):
        return None
    parsed = urlparse(url)
    clean = unquote(parsed.path)
    if not clean or clean == "/healthz":
        return None
    if clean.startswith("/"):
        target = dist_dir / clean.lstrip("/")
    else:
        target = base_file.parent / clean
    if clean.endswith("/") or (target.exists() and target.is_dir()):
        target = target / "index.html"
    return target


def validate_site(settings: Settings, dist_dir: Path) -> list[Finding]:
    findings: list[Finding] = []
    index = dist_dir / "index.html"
    if not index.exists():
        return [Finding("error", "site.index", "index.html was not generated", "dist/index.html")]

    for page in [index, dist_dir / "404.html"]:
        if not page.exists():
            findings.append(Finding("error", "site.404", "Custom 404 page is missing", page.name))
            continue
        parser = _parse_html(page)
        relative = page.relative_to(dist_dir).as_posix()
        if not parser.html_lang:
            findings.append(Finding("error", "html.lang", "The <html> element has no lang attribute", relative))
        if page == index:
            if not parser.title.strip():
                findings.append(Finding("error", "html.title", "The document has no title", relative))
            if not parser.meta.get("description"):
                findings.append(Finding("error", "html.description", "The document has no meta description", relative))
            if "width=device-width" not in parser.meta.get("viewport", ""):
                findings.append(Finding("error", "html.viewport", "A responsive viewport meta tag is required", relative))
            if parser.h1 != 1:
                findings.append(
                    Finding("error", "html.h1", f"Expected exactly one h1, found {parser.h1}", relative)
                )
            for required in ("about", "projects", "skills", "experience", "contact"):
                if required not in parser.sections:
                    findings.append(
                        Finding("error", "html.section", f"Required section #{required} is missing", relative)
                    )
        for image in parser.images:
            if "alt" not in image:
                findings.append(Finding("error", "html.img.alt", "Every image requires an alt attribute", relative))
        for script in parser.scripts:
            if _is_external(script):
                findings.append(
                    Finding("error", "html.external-asset", f"External script is forbidden: {script}", relative)
                )
        for stylesheet in parser.stylesheets:
            if _is_external(stylesheet):
                findings.append(
                    Finding("error", "html.external-asset", f"External stylesheet is forbidden: {stylesheet}", relative)
                )
        for link in parser.links:
            target = _target_for(link, page, dist_dir)
            if target is not None and not target.exists():
                findings.append(
                    Finding("error", "html.link", f"Broken internal link: {link}", relative)
                )

    # Check CSS url() references (none expected today, but enforce the rule).
    for stylesheet in dist_dir.glob("assets/**/*.css"):
        for match in re.finditer(r"url\(([^)]+)\)", stylesheet.read_text(encoding="utf-8", errors="replace")):
            raw = match.group(1).strip().strip("'\"")
            if raw.startswith("data:") or _is_external(raw) or raw.startswith("#"):
                continue
            target = (stylesheet.parent / unquote(urlparse(raw).path)).resolve()
            if not target.exists():
                findings.append(
                    Finding(
                        "error",
                        "css.asset",
                        f"CSS references a missing asset: {raw}",
                        stylesheet.relative_to(dist_dir).as_posix(),
                    )
                )

    required_files = ["index.html", "404.html", "resume.pdf", "robots.txt", "build-info.json"]
    for name in required_files:
        if not (dist_dir / name).exists():
            findings.append(Finding("error", "site.file", f"Required build artifact is missing: {name}"))
    return findings


# ---------------------------------------------------------------------------
# Dockerfile / NGINX / Terraform / ArgoCD
# ---------------------------------------------------------------------------
def validate_dockerfile(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    if not path.exists():
        return [Finding("error", "dockerfile.missing", "Dockerfile not found", str(path))]
    text = path.read_text(encoding="utf-8")
    upper = text.upper()
    froms = re.findall(r"(?im)^\s*FROM\s+(\S+)", text)
    if len(froms) < 2:
        findings.append(Finding("error", "dockerfile.multistage", "The Dockerfile must use a multi-stage build", str(path)))
    for image in froms:
        if image.endswith(":latest"):
            findings.append(Finding("error", "dockerfile.latest", f"Base image uses mutable :latest: {image}", str(path)))
        if ":" not in image.split("/")[-1] and "@" not in image:
            findings.append(Finding("error", "dockerfile.pinned", f"Base image is not version-pinned: {image}", str(path)))
    if "USER NGINX" not in upper and "USER 101" not in upper:
        findings.append(Finding("error", "dockerfile.nonroot", "Container must run as a non-root user", str(path)))
    if not re.search(r"(?im)^\s*EXPOSE\s+8080\b", text):
        findings.append(Finding("error", "dockerfile.port", "The runtime image must expose port 8080", str(path)))
    if "HEALTHCHECK" not in upper:
        findings.append(Finding("error", "dockerfile.healthcheck", "A HEALTHCHECK instruction is required", str(path)))
    if re.search(r"(?im)^\s*ADD\s+https?://", text):
        findings.append(Finding("error", "dockerfile.add-remote", "Remote ADD is not allowed", str(path)))
    if "COPY --FROM=BUILD" not in upper:
        findings.append(Finding("error", "dockerfile.artifacts", "Final stage must copy built assets from the build stage", str(path)))
    return findings


def validate_nginx(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    if not path.exists():
        return [Finding("error", "nginx.missing", "NGINX configuration not found", str(path))]
    text = path.read_text(encoding="utf-8")
    # Security headers live in a shared snippet that NGINX includes from every
    # location with its own cache policy; validate the effective configuration.
    headers = path.parent / "security-headers.conf"
    if headers.exists():
        text += "\n" + headers.read_text(encoding="utf-8")
    checks = {
        "nginx.port": (r"listen\s+8080", "NGINX must listen on port 8080"),
        "nginx.health": (r"location\s*=\s*/healthz", "A /healthz endpoint is required"),
        "nginx.nosniff": (r"X-Content-Type-Options", "X-Content-Type-Options header is required"),
        "nginx.frame": (r"X-Frame-Options", "X-Frame-Options header is required"),
        "nginx.referrer": (r"Referrer-Policy", "Referrer-Policy header is required"),
        "nginx.csp": (r"Content-Security-Policy", "Content-Security-Policy header is required"),
        "nginx.cache": (r"immutable", "Fingerprinted assets need an immutable cache policy"),
        "nginx.no-cache": (r"no-cache", "HTML documents need a short-lived cache policy"),
        "nginx.404": (r"404\.html", "A custom 404 page must be configured"),
        "nginx.tokens": (r"server_tokens\s+off", "server_tokens must be disabled"),
    }
    for rule, (pattern, message) in checks.items():
        if not re.search(pattern, text, re.IGNORECASE):
            findings.append(Finding("error", rule, message, str(path)))
    return findings


def validate_manifests(settings: Settings) -> list[Finding]:
    findings: list[Finding] = []
    directory = settings.k8s_dir
    if not directory.exists():
        return [Finding("error", "k8s.missing", "Kubernetes manifest directory not found", str(directory))]

    documents: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.yaml")):
        documents.extend(read_yaml_all(path))
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for document in documents:
        by_kind.setdefault(str(document.get("kind")), []).append(document)

    for required in ("Namespace", "ConfigMap", "Deployment", "Service", "Ingress"):
        if required not in by_kind:
            findings.append(Finding("error", "k8s.required", f"Required object is missing: {required}"))

    deployments = by_kind.get("Deployment", [])
    if deployments:
        deployment = deployments[0]
        metadata = deployment.get("metadata", {})
        spec = deployment.get("spec", {})
        template = spec.get("template", {}).get("spec", {})
        containers = template.get("containers", [])
        if metadata.get("namespace") != settings.namespace:
            findings.append(Finding("error", "k8s.namespace", "Deployment is in the wrong namespace", "deployment.yaml"))
        if int(spec.get("replicas", 1)) < 2:
            findings.append(Finding("error", "k8s.replicas", "Deployment must run at least two replicas", "deployment.yaml"))
        strategy = spec.get("strategy", {})
        if strategy.get("type") != "RollingUpdate":
            findings.append(Finding("error", "k8s.strategy", "Deployment must use RollingUpdate", "deployment.yaml"))
        roll = strategy.get("rollingUpdate", {})
        if int(roll.get("maxUnavailable", 1)) != 0 or int(roll.get("maxSurge", 0)) < 1:
            findings.append(
                Finding(
                    "error",
                    "k8s.rolling",
                    "Rolling update must use maxUnavailable: 0 and maxSurge: 1",
                    "deployment.yaml",
                )
            )
        if not containers:
            findings.append(Finding("error", "k8s.container", "Deployment has no containers", "deployment.yaml"))
        else:
            container = containers[0]
            image = str(container.get("image", ""))
            if image.endswith(":latest"):
                findings.append(
                    Finding(
                        "error",
                        "k8s.image",
                        "Deployment must reference an immutable release tag, not :latest",
                        "deployment.yaml",
                    )
                )
            elif "bootstrap" in image:
                findings.append(
                    Finding(
                        "warning",
                        "k8s.bootstrap",
                        "Deployment still references the bootstrap image; the first promotion will replace it",
                        "deployment.yaml",
                    )
                )
            resources = container.get("resources", {})
            if not resources.get("requests") or not resources.get("limits"):
                findings.append(
                    Finding("error", "k8s.resources", "CPU and memory requests/limits are required", "deployment.yaml")
                )
            for probe_name in ("readinessProbe", "livenessProbe"):
                probe = container.get(probe_name, {})
                if probe.get("httpGet", {}).get("path") != "/healthz":
                    findings.append(
                        Finding("error", f"k8s.{probe_name}", f"{probe_name} must target /healthz", "deployment.yaml")
                    )
            security = container.get("securityContext", {})
            if security.get("allowPrivilegeEscalation") is not False:
                findings.append(
                    Finding(
                        "error",
                        "k8s.privilege",
                        "allowPrivilegeEscalation must be false",
                        "deployment.yaml",
                    )
                )
            if security.get("readOnlyRootFilesystem") is not True:
                findings.append(
                    Finding("error", "k8s.readonly", "readOnlyRootFilesystem must be true", "deployment.yaml")
                )
            if security.get("capabilities", {}).get("drop") != ["ALL"]:
                findings.append(
                    Finding("error", "k8s.capabilities", "All Linux capabilities must be dropped", "deployment.yaml")
                )
        if template.get("securityContext", {}).get("runAsNonRoot") is not True:
            findings.append(Finding("error", "k8s.nonroot", "Pod securityContext must set runAsNonRoot", "deployment.yaml"))
        if template.get("automountServiceAccountToken") is not False:
            findings.append(
                Finding(
                    "warning",
                    "k8s.token",
                    "automountServiceAccountToken should be false for this workload",
                    "deployment.yaml",
                )
            )

    services = by_kind.get("Service", [])
    if services:
        service = services[0]
        if service.get("spec", {}).get("type") != "ClusterIP":
            findings.append(Finding("error", "k8s.service", "Service must be ClusterIP", "service.yaml"))
        ports = service.get("spec", {}).get("ports", [])
        if not ports or int(ports[0].get("port", 0)) != 80:
            findings.append(Finding("error", "k8s.service-port", "Service must expose port 80", "service.yaml"))

    ingresses = by_kind.get("Ingress", [])
    if ingresses:
        ingress = ingresses[0]
        annotations = ingress.get("metadata", {}).get("annotations", {})
        if str(annotations.get("nginx.ingress.kubernetes.io/ssl-redirect", "")).lower() != "true":
            findings.append(
                Finding("error", "k8s.tls-redirect", "Ingress must force HTTPS redirects", "ingress.yaml")
            )
        if not ingress.get("spec", {}).get("tls"):
            findings.append(Finding("error", "k8s.tls", "Ingress must terminate TLS", "ingress.yaml"))

    argocd = settings.argocd_dir / "application.yaml"
    if not argocd.exists():
        findings.append(Finding("error", "argocd.missing", "ArgoCD Application manifest not found", str(argocd)))
    else:
        application = read_yaml_all(argocd)
        if not application:
            findings.append(Finding("error", "argocd.parse", "ArgoCD Application is not valid YAML", str(argocd)))
        else:
            spec = application[0].get("spec", {})
            sync = spec.get("syncPolicy", {})
            automated = sync.get("automated", {})
            if not (automated.get("prune") and automated.get("selfHeal")):
                findings.append(
                    Finding(
                        "error",
                        "argocd.sync",
                        "ArgoCD must enable automated prune and selfHeal",
                        str(argocd),
                    )
                )
            if int(spec.get("revisionHistoryLimit", 0)) < 10:
                findings.append(
                    Finding("error", "argocd.history", "ArgoCD must retain at least 10 revisions", str(argocd))
                )
            if spec.get("source", {}).get("targetRevision") != "main":
                findings.append(
                    Finding("warning", "argocd.revision", "ArgoCD should track the main revision", str(argocd))
                )

    return findings


def validate_terraform(settings: Settings) -> list[Finding]:
    findings: list[Finding] = []
    root = settings.project_dir / "deploy" / "terraform"
    if not root.exists():
        return [Finding("error", "terraform.missing", "Terraform configuration is missing", str(root))]
    combined = "\n".join(
        path.read_text(encoding="utf-8", errors="replace") for path in root.rglob("*.tf")
    )
    checks = {
        "azurerm_resource_group": "Terraform must declare the resource group",
        "azurerm_container_registry": "Terraform must declare the container registry",
        "azurerm_kubernetes_cluster": "Terraform must declare AKS",
        "azurerm_role_assignment": "Terraform must declare the AcrPull role assignment",
        "AcrPull": "The kubelet identity must receive AcrPull",
        "admin_enabled": "ACR admin must be explicitly configured",
        "output": "Terraform must declare outputs",
        "variable": "Terraform must use input variables",
    }
    for needle, message in checks.items():
        if needle not in combined:
            findings.append(Finding("error", "terraform.resource", message, str(root)))
    for file_name in ("main.tf", "variables.tf", "outputs.tf"):
        if not (root / file_name).exists() and not list(root.rglob(file_name)):
            findings.append(Finding("error", "terraform.file", f"Missing Terraform file: {file_name}", str(root)))
    backend = root / "backend.tf"
    backend_example = root / "backend.tf.example"
    if not backend.exists() and not backend_example.exists():
        findings.append(Finding("error", "terraform.backend", "Remote state backend configuration is missing", str(root)))
    if "admin_enabled" in combined and not re.search(r"admin_enabled\s*=\s*false", combined):
        findings.append(Finding("error", "terraform.acr-admin", "ACR admin account must be disabled", str(root)))
    if not re.search(r"node_count\s*=\s*var\.", combined):
        findings.append(Finding("error", "terraform.node-count", "Node count must be a variable", str(root)))
    return findings


def validate_pipeline_yaml(settings: Settings) -> list[Finding]:
    findings: list[Finding] = []
    path = settings.project_dir / "azure-pipelines.yml"
    if not path.exists():
        return [Finding("error", "pipeline.missing", "azure-pipelines.yml is missing", str(path))]
    text = path.read_text(encoding="utf-8")
    checks = {
        "pipeline.main": (r"branches:\s*[\s\S]{0,80}main", "Pipeline must trigger on main"),
        "pipeline.pr": (r"(?m)^pr:", "Pull-request validation must be configured"),
        "pipeline.python": (r"python", "Pipeline must build the Python site"),
        "pipeline.pytest": (r"pytest", "Pipeline must run the test suite"),
        "pipeline.docker": (r"[Dd]ocker", "Pipeline must build a container image"),
        "pipeline.acr": (r"acr|containerRegistry", "Pipeline must publish to ACR"),
        "pipeline.trivy": (r"trivy|vulnerability", "Pipeline must include a vulnerability scan"),
        "pipeline.manifest": (r"manifest|deployment\.yaml", "Pipeline must promote the image tag to the manifest repo"),
    }
    for rule, (pattern, message) in checks.items():
        if not re.search(pattern, text):
            findings.append(Finding("error", rule, message, str(path)))
    if re.search(r"(?i)(password|registry_password|acr_password)\s*[:=]\s*['\"]?[^\s'\"]{6,}", text):
        findings.append(Finding("error", "pipeline.secret", "Pipeline must not contain registry credentials", str(path)))
    return findings


# ---------------------------------------------------------------------------
# Secret scanning
# ---------------------------------------------------------------------------
_SECRET_RULES = [
    ("secret.aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("secret.private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("secret.github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("secret.azure-key", re.compile(r"AccountKey\s*=\s*[A-Za-z0-9+/=]{20,}")),
    (
        "secret.generic",
        re.compile(
            r"""(?i)\b(?:password|passwd|secret|api[_-]?key|apikey|client[_-]?secret|access[_-]?token)\b\s*[:=]\s*["'][^"'\s]{8,}["']"""
        ),
    ),
]
_PLACEHOLDER_MARKERS = (
    "example",
    "placeholder",
    "changeme",
    "change_me",
    "your-",
    "your_",
    "${",
    "$(",
    "<",
    "redacted",
    "not-a-real",
    "xxxx",
    "dummy",
)


def _scan_targets(settings: Settings) -> list[Path]:
    targets: list[Path] = []
    for root in (settings.portfolio_dir, settings.project_dir / "deploy"):
        if root.exists():
            targets.extend(iter_files(root, TEXT_SUFFIXES))
    for extra in ("azure-pipelines.yml", "README.md", "Dockerfile"):
        path = settings.project_dir / extra
        if path.exists():
            targets.append(path)
    excluded_parts = {".git", "__pycache__", ".deployflow", "node_modules", "tests"}
    return [
        path
        for path in targets
        if not any(part in excluded_parts for part in path.parts)
    ]


def scan_secrets(settings: Settings) -> list[Finding]:
    findings: list[Finding] = []
    for path in _scan_targets(settings):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        relative = path.relative_to(settings.project_dir).as_posix()
        for number, line in enumerate(text.splitlines(), start=1):
            lowered = line.lower()
            if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
                continue
            if "re.compile" in line or "secret." in lowered and "rule" in lowered:
                continue
            for rule, pattern in _SECRET_RULES:
                match = pattern.search(line)
                if match:
                    findings.append(
                        Finding(
                            "error",
                            rule,
                            "Potential credential committed to the repository (value redacted)",
                            relative,
                            number,
                        )
                    )
    return findings


# ---------------------------------------------------------------------------
# Built image content
# ---------------------------------------------------------------------------
_IMAGE_ALLOWED_SUFFIXES = {".html", ".css", ".js", ".svg", ".json", ".txt", ".pdf", ".ico", ".png", ".webp"}
_IMAGE_FORBIDDEN_PARTS = {".git", "node_modules", "__pycache__"}


def scan_image(artifact: ImageArtifact) -> list[Finding]:
    findings: list[Finding] = []
    if not artifact.layer_path.exists():
        return [Finding("error", "image.missing", "Image layer is missing", artifact.tag)]
    with tarfile.open(artifact.layer_path, mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            if any(part in name.split("/") for part in _IMAGE_FORBIDDEN_PARTS):
                findings.append(Finding("error", "image.excluded", f"Build metadata leaked into image: {name}", artifact.tag))
            if member.issym() or member.islnk():
                findings.append(Finding("error", "image.symlink", f"Symlink in image layer: {name}", artifact.tag))
            if member.isfile():
                suffix = Path(name).suffix.lower()
                if suffix and suffix not in _IMAGE_ALLOWED_SUFFIXES:
                    findings.append(
                        Finding("warning", "image.suffix", f"Unexpected file type in image: {name}", artifact.tag)
                    )
                if suffix in {".html", ".css", ".js", ".json", ".txt", ".svg"} and member.size < 2_000_000:
                    handle = tar.extractfile(member)
                    if not handle:
                        continue
                    text = handle.read().decode("utf-8", errors="replace")
                    for number, line in enumerate(text.splitlines(), start=1):
                        if any(marker in line.lower() for marker in _PLACEHOLDER_MARKERS):
                            continue
                        for rule, pattern in _SECRET_RULES:
                            if pattern.search(line):
                                findings.append(
                                    Finding(
                                        "error",
                                        rule,
                                        f"Potential credential in image file {name} (value redacted)",
                                        artifact.tag,
                                        number,
                                    )
                                )
    return findings


# ---------------------------------------------------------------------------
# Aggregate
# ---------------------------------------------------------------------------
def run_validations(settings: Settings, dist_dir: Path) -> ValidationReport:
    report = ValidationReport()
    report.extend(validate_site(settings, dist_dir))
    report.extend(validate_dockerfile(settings.dockerfile))
    report.extend(validate_nginx(settings.nginx_conf))
    report.extend(validate_manifests(settings))
    report.extend(validate_terraform(settings))
    report.extend(validate_pipeline_yaml(settings))
    report.extend(scan_secrets(settings))
    return report
