import re
import unittest
from pathlib import Path


class TestContainerSpec(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project_root = Path(__file__).resolve().parent.parent
        cls.scripts_dir = cls.project_root / "skills" / "cloud-swarm" / "scripts"
        cls.dockerfile_path = cls.scripts_dir / "Dockerfile"

        if not cls.dockerfile_path.is_file():
            raise FileNotFoundError(f"Dockerfile not found at {cls.dockerfile_path}")
        cls.dockerfile_content = cls.dockerfile_path.read_text(encoding="utf-8")

    def test_base_image(self):
        self.assertRegex(
            self.dockerfile_content,
            r"FROM\s+python:3\.12-slim",
            "Base image must be python:3.12-slim",
        )

    def test_environment_variables(self):
        required_env_vars = [
            r"PYTHONUNBUFFERED=1",
            r"DEBIAN_FRONTEND=noninteractive",
            r"GEMINI_HOME=/home/worker/\.gemini",
            r"AGYSTACK_PLUGIN_DIR=/home/worker/\.gemini/config/plugins/agystack",
            r"TLA2TOOLS_JAR=/opt/agystack/tla2tools-1\.7\.4\.jar",
            r"TLA2TOOLS=/opt/agystack/tla2tools-1\.7\.4\.jar",
            r'JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=45\.0"',
        ]
        for env_var in required_env_vars:
            self.assertTrue(
                re.search(env_var, self.dockerfile_content),
                f"Missing required environment variable definition: {env_var}",
            )

    def test_gemini_home_and_plugin_directory(self):
        self.assertIn("GEMINI_HOME=/home/worker/.gemini", self.dockerfile_content)
        self.assertIn(
            "AGYSTACK_PLUGIN_DIR=/home/worker/.gemini/config/plugins/agystack",
            self.dockerfile_content,
        )
        self.assertRegex(
            self.dockerfile_content,
            r"mkdir\s+-p\s+.*\/home\/worker\/\.gemini\/config\/plugins\/agystack",
        )
        self.assertRegex(
            self.dockerfile_content,
            r"chown\s+-R\s+worker:worker\s+.*\/home\/worker",
        )

    def test_system_packages(self):
        required_packages = [
            "git",
            "git-lfs",
            "curl",
            "zip",
            "unzip",
            "xz-utils",
            "ca-certificates",
            "gnupg",
            "bubblewrap",
            "util-linux",
            "procps",
            "openjdk-21-jdk-headless",
        ]
        for pkg in required_packages:
            pattern = rf"\b{re.escape(pkg)}\b"
            self.assertTrue(
                re.search(pattern, self.dockerfile_content),
                f"Missing required system package in Dockerfile: {pkg}",
            )
        self.assertIn("NODE_VERSION=22.24.0", self.dockerfile_content)
        self.assertIn("BUN_VERSION=1.3.14", self.dockerfile_content)

    def test_formal_and_js_toolchain_without_rust_bloat(self):
        self.assertIn("https://nodejs.org/dist/v${NODE_VERSION}/", self.dockerfile_content)
        self.assertIn("https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/", self.dockerfile_content)
        self.assertIn("tla2tools-1.7.4.jar", self.dockerfile_content)
        self.assertGreaterEqual(self.dockerfile_content.count("sha256sum -c -"), 3)
        self.assertIn("/home/worker/.cache/agystack-tla/tla2tools-1.7.4.jar", self.dockerfile_content)
        self.assertIn("--require-hashes -r /app/requirements-tools.txt", self.dockerfile_content)
        self.assertNotIn("deb.nodesource.com", self.dockerfile_content)
        self.assertNotIn("bun.sh/install", self.dockerfile_content)
        self.assertNotIn("| bash", self.dockerfile_content)
        self.assertNotIn("sh.rustup.rs", self.dockerfile_content)
        self.assertNotIn("build-essential", self.dockerfile_content)

    def test_worker_user(self):
        self.assertRegex(
            self.dockerfile_content,
            r"useradd\s+-m\s+-u\s+1000\s+-s\s+/bin/bash\s+worker",
            "Non-root worker user with UID 1000 must be created",
        )
        self.assertRegex(
            self.dockerfile_content,
            r"\bUSER\s+worker\b",
            "Dockerfile should switch to worker user",
        )

    def test_git_lfs(self):
        self.assertIn("git lfs install --system", self.dockerfile_content)

    def test_antigravity_and_entrypoint(self):
        self.assertIn("COPY requirements.txt /app/requirements.txt", self.dockerfile_content)
        self.assertIn("pip install --no-cache-dir -r /app/requirements.txt", self.dockerfile_content)
        self.assertIn('ENTRYPOINT ["python", "/app/cloud_worker.py"]', self.dockerfile_content)

    def test_plugin_skills_and_rules_copied(self):
        self.assertRegex(
            self.dockerfile_content,
            r"COPY\s+skills\s+\/home\/worker\/\.gemini\/config\/plugins\/agystack\/skills",
        )
        self.assertRegex(
            self.dockerfile_content,
            r"COPY\s+rules\s+\/home\/worker\/\.gemini\/config\/plugins\/agystack\/rules",
        )
        self.assertRegex(
            self.dockerfile_content,
            r"COPY\s+agents\s+\/home\/worker\/\.gemini\/config\/plugins\/agystack\/agents",
        )

    def test_cargo_deny_not_in_dockerfile(self):
        self.assertNotIn(
            "cargo-deny",
            self.dockerfile_content,
            "cargo-deny must not be referenced in Dockerfile",
        )


if __name__ == "__main__":
    unittest.main()
