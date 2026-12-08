"""Check the deployable SMS alert relay without using real SMTP or SMS data."""
import http.client
import importlib.util
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps/sms-mail-bridge"


def documents(path):
    return [doc for doc in yaml.safe_load_all((ROOT / path).read_text()) if doc]


def load_relay():
    spec = importlib.util.spec_from_file_location("infra_sms_alert_relay", APP / "relay.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DeploymentTests(unittest.TestCase):
    def test_flux_registers_app_only_after_secrets_and_tls(self):
        self.assertIn("sms-mail-bridge.yaml",
                      documents("clusters/home/kustomization.yaml")[0]["resources"])
        self.assertIn("sms-mail-bridge.yaml",
                      documents("infrastructure/namespaces/kustomization.yaml")[0]["resources"])
        flux = documents("clusters/home/sms-mail-bridge.yaml")[0]["spec"]
        self.assertEqual(flux["path"], "./apps/sms-mail-bridge")
        self.assertEqual({d["name"] for d in flux["dependsOn"]}, {"cluster-secrets", "infra-tls"})

    def test_workload_and_route_expose_only_https_post(self):
        pod = documents("apps/sms-mail-bridge/deployment.yaml")[0]["spec"]["template"]["spec"]
        container = pod["containers"][0]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(container["envFrom"], [{"secretRef": {"name": "sms-mail-bridge-config"}}])
        path = load_relay().PATH
        route = documents("apps/sms-mail-bridge/ingressroute.yaml")[-1]["spec"]
        self.assertEqual(route["entryPoints"], ["websecure"])
        self.assertIn("tls", route)
        self.assertEqual(route["routes"][0]["match"],
                         f"Host(`sms-alert.kulikov.uk`) && Path(`{path}`) && Method(`POST`)")
        self.assertFalse(route["routes"][0]["observability"]["accessLogs"])
        self.assertEqual(documents("apps/sms-mail-bridge/service.yaml")[0]["spec"]["type"],
                         "ClusterIP")
        net = documents("apps/sms-mail-bridge/networkpolicy.yaml")[0]["spec"]
        self.assertEqual(net["ingress"][0]["from"][0]["namespaceSelector"]["matchLabels"],
                         {"kubernetes.io/metadata.name": "traefik"})
        self.assertEqual(net["egress"][-1]["ports"], [{"protocol": "TCP", "port": 465}])

    def test_local_http_to_mocked_smtp_never_includes_the_original_sms(self):
        module = load_relay()
        token = "fake-local-test-token-do-not-use"
        env = {"SMTP_HOST": "smtp.example.test", "SMTP_FROM": "bridge@example.test",
               "SMTP_TO": "inbox@example.test", "SMTP_USER": "example", "SMTP_PASSWORD": "fake"}
        with patch.object(module.smtplib, "SMTP_SSL") as factory:
            with module.HTTPServer(("127.0.0.1", 0), module.RelayHandler) as server:
                server.authorization = ("Bearer " + token).encode()
                server.sms_title = "Receive SMS"
                server.rules = module.load_rules(json.dumps([
                    {"contains_all": ["From: Example", "out for delivery"],
                     "summary": "Parcel out for delivery."},
                ]))
                server.deliver = module.smtp_sender(env)
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def request(method, path, title="", message="", authorize=True):
                        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                        headers = {"Content-Type": "application/json"}
                        if authorize:
                            headers["Authorization"] = "Bearer " + token
                        try:
                            conn.request(method, path,
                                         json.dumps({"title": title, "message": message}), headers)
                            return conn.getresponse().status
                        finally:
                            conn.close()
                    self.assertEqual(request("GET", "/healthz"), 204)
                    synthetic = "From: Example\nout for delivery: private example 112233"
                    self.assertEqual(request("POST", module.PATH, "Receive SMS", synthetic, False), 401)
                    self.assertEqual(request("POST", module.PATH,
                                             "Receive SMS (Verification Code)", synthetic), 204)
                    factory.assert_not_called()
                    self.assertEqual(request("POST", module.PATH, "Receive SMS", synthetic), 204)
                    factory.assert_called_once()
                    smtp = factory.return_value.__enter__.return_value
                    self.assertEqual(smtp.send_message.call_args.args[0].get_content().strip(),
                                     "Parcel out for delivery.")
                finally:
                    server.shutdown()
                    thread.join(timeout=3)
