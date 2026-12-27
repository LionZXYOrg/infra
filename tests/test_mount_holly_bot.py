from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
NAME = "mount-holly-bot"
IMAGE = f"ghcr.io/lionzxyorg/{NAME}"


def read(path):
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


class MountHollyBotFluxTest(unittest.TestCase):
    def test_namespaced_workload_waits_for_namespaces_and_secrets(self):
        ns = read(f"infrastructure/namespaces/{NAME}.yaml")
        ns_index = read("infrastructure/namespaces/kustomization.yaml")
        flux_index = read("clusters/home/kustomization.yaml")
        spec = read(f"clusters/home/{NAME}.yaml")["spec"]

        self.assertEqual(ns["metadata"]["name"], NAME)
        self.assertEqual(ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertIn(f"{NAME}.yaml", ns_index["resources"])
        self.assertIn(f"{NAME}.yaml", flux_index["resources"])
        self.assertIn(f"{NAME}-source.yaml", flux_index["resources"])
        self.assertEqual(spec["targetNamespace"], NAME)
        self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": NAME})
        self.assertEqual(
            {entry["name"] for entry in spec["dependsOn"]},
            {"infra-namespaces", "cluster-secrets"},
        )
        self.assertEqual(spec["path"], "./deploy/standalone")
        self.assertTrue(spec["wait"])

    def test_enablement_requires_matching_immutable_pins(self):
        source = read(f"clusters/home/{NAME}-source.yaml")["spec"]
        spec = read(f"clusters/home/{NAME}.yaml")["spec"]
        [image] = spec["images"]
        commit = source["ref"]["commit"]

        self.assertEqual(source["url"], f"https://github.com/LionZXYOrg/{NAME}")
        self.assertEqual(image["name"], IMAGE)
        self.assertEqual(image["newTag"], f"sha-{commit}")
        if commit == "APP_COMMIT_SHA":
            self.assertTrue(source["suspend"])
            self.assertTrue(spec["suspend"])
            self.assertEqual(image["digest"], "APP_IMAGE_DIGEST")
        else:
            self.assertRegex(commit, r"^[0-9a-f]{40}$")
            self.assertRegex(image["digest"], r"^sha256:[0-9a-f]{64}$")
