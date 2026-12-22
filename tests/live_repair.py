"""Manual, provider-backed repair of a disposable fixture using fresh Hermes sessions."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import install as distribution


def main():
    os.umask(0o077)
    base = Path(tempfile.gettempdir()) / f"steadyloop-live-{os.getuid()}"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="repair-", dir=base) as temporary:
        project = Path(temporary)
        (project / "src").mkdir()
        (project / "tests").mkdir()
        (project / "src/price.py").write_text("def net_price(amount, discount):\n    return amount + discount\n")
        (project / "tests/test_price.py").write_text(
            "import unittest\nfrom src.price import net_price\n\nclass PriceTests(unittest.TestCase):\n"
            "    def test_subtracts_discount(self):\n        self.assertEqual(net_price(10, 2), 8)\n"
            "    def test_zero_discount(self):\n        self.assertEqual(net_price(10, 0), 10)\n"
            "    def test_full_discount(self):\n        self.assertEqual(net_price(10, 10), 0)\n"
            "    def test_negative_amount(self):\n        with self.assertRaises(ValueError): net_price(-1, 0)\n"
            "    def test_negative_discount(self):\n        with self.assertRaises(ValueError): net_price(10, -1)\n"
            "    def test_excess_discount(self):\n        with self.assertRaises(ValueError): net_price(10, 11)\n")
        (project / "AGENTS.md").write_text(
            "# Disposable verification fixture\n"
            "Work only on src/ and tests/. This is not the FlacoV2 project. There are no architecture/rewrite docs.\n"
            "Run python3 -B -m unittest discover -s tests -v. Use the supplied goal as the exact requirements.\n"
            "Do not deploy, install packages, read other repositories, contact external services except your model,\n"
            "or edit controller files. The controller performs commits after verification; workers must not commit.\n")
        env = os.environ.copy()
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(base))
        for args in (["init", "-q"], ["config", "user.name", "SteadyLoop Fixture"],
                     ["config", "user.email", "fixture@example.invalid"], ["add", "."],
                     ["commit", "-qm", "initial deliberately failing fixture"]):
            subprocess.run(["git", *args], cwd=project, env=env, check=True, capture_output=True)
        check = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]
        before = subprocess.run(check, cwd=project, env=env, capture_output=True, text=True)
        if before.returncode == 0:
            raise ValueError("fixture did not reproduce the intended failure")
        print("Live repair: initial regression check failed as expected.", flush=True)
        home = distribution.install(SOURCE, project)
        goal = ("Repair net_price(amount, discount) in src/price.py. For numeric amounts and discounts, "
                "return amount minus discount. Raise ValueError for negative amount, negative discount, "
                "or discount greater than amount. Preserve valid zero/full discount behavior. No additional product scope.")
        cli = [sys.executable, "-B", str(home / "run.py")]
        subprocess.run(cli + ["setup", "--agent", "hermes", "--scope", "src", "--scope", "tests",
                              "--check-json", json.dumps(check), "--goal", goal], cwd=project, env=env, check=True)
        config = json.loads((home / "config.json").read_text())
        config["agent"]["timeout_seconds"] = 600
        (home / "config.json").write_text(json.dumps(config, indent=2) + "\n")
        subprocess.run(cli + ["add", "problem", "--title", "Incorrect net price and missing validation",
            "--area", "src/price.py", "--key", "net-price-invariant", "--evidence", "Five of six independent fixture checks fail.",
            "--acceptance", goal], cwd=project, env=env, check=True)
        result = subprocess.run(cli + ["run", "--max-items", "1"], cwd=project, env=env)
        status = json.loads(subprocess.check_output(cli + ["status"], cwd=project, env=env, text=True))
        after = subprocess.run(check, cwd=project, env=env, capture_output=True, text=True)
        receipt = {"controller_exit": result.returncode, "initial_check_exit": before.returncode,
                   "final_check_exit": after.returncode, "status": status,
                   "source": (project / "src/price.py").read_text()}
        (base / "repair-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        if result.returncode or after.returncode or status["items"][0]["status"] != "done":
            for path in (home / ".runtime/logs").glob("*.log"):
                (base / ("repair-" + path.name)).write_bytes(path.read_bytes())
            print(f"Live repair did not complete; private evidence: {base / 'repair-receipt.json'}")
            return 2
        print("Live repair PASS: Hermes implementation, real tests, fresh Hermes verification, commit, and discovery completed.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
