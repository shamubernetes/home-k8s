"""Offline contract for the staged feedback workloads and their live sibling."""
import json
from pathlib import Path
import subprocess
import unittest


SERVICES = Path(__file__).resolve().parents[2] / "kubernetes/apps/services"
STAGE = SERVICES / "feedback-updates"


def resources(path):
    rendered = (subprocess.check_output(["kubectl", "kustomize", path])
                if path.is_dir() else path.read_bytes())
    return {(doc["kind"], doc["metadata"]["name"]): doc
            for doc in json.loads(subprocess.check_output(
                ["yq", "eval-all", "-o=json", "[.]", "-"], input=rendered))}


def peers(rules, direction):
    return [(peer["matchLabels"]["k8s:io.kubernetes.pod.namespace"],
             peer["matchLabels"]["app.kubernetes.io/name"], port["port"])
            for rule in rules for peer in rule[direction]
            for group in rule["toPorts"] for port in group["ports"]]


class FeedbackUpdates(unittest.TestCase):
    def test_staged_only(self):
        active = resources(SERVICES)
        self.assertIn(("Kustomization", "feedback-bridge"), active)
        self.assertFalse(any(obj.get("spec", {}).get("path", "").startswith(
            "./kubernetes/apps/services/feedback-updates") for obj in active.values()))
        # Discover the optional child through the same wrappers as other apps.
        children = [obj for path in SERVICES.glob("*/ks.yaml")
                    for obj in resources(path).values()
                    if obj["metadata"]["name"] == "feedback-updates"]
        self.assertEqual(len(children), 1, "expected one staged feedback-updates Flux child")
        spec = children[0]["spec"]
        self.assertTrue(spec["suspend"])
        self.assertEqual(spec["targetNamespace"], "feedback-updates")
        app = resources(SERVICES.parents[2] / spec["path"])
        self.assertTrue(app["CronJob", "feedback-publisher"]["spec"]["suspend"])
        relay = app["Deployment", "feedback-relay"]["spec"]
        self.assertEqual(relay["replicas"], 0)
        env = relay["template"]["spec"]["containers"][0]["env"]
        self.assertEqual(next(e["value"] for e in env if e["name"] == "WAKE_ENABLED"), "false")
        self.assertFalse(any(kind in {"Ingress", "HTTPRoute", "Gateway"} for kind, _ in app))
        self.assertEqual(resources(SERVICES / "feedback-bridge/app")[
            "NetworkPolicy", "feedback-sanitizer"]["spec"]["egress"], [])

    def test_private_inputs(self):
        app = resources(STAGE / "app")
        self.assertFalse(any(kind in {"Secret", "RoleBinding", "Role"} for kind, _ in app))
        sources = {}
        for (kind, _), obj in app.items():
            if kind == "ExternalSecret":
                spec = obj["spec"]
                self.assertNotIn("template", spec["target"])
                self.assertNotIn("dataFrom", spec)
                sources[spec["target"]["name"]] = {d["remoteRef"]["key"] for d in spec["data"]}
        for kind, name, secrets, claim in [
            ("CronJob", "feedback-publisher", {"feedback-publisher"}, "feedback-evidence"),
            ("Deployment", "feedback-relay", {"feedback-relay", "feedback-edge"}, "feedback-tokens"),
        ]:
            spec = app[kind, name]["spec"]
            pod = spec.get("jobTemplate", {}).get("spec", spec)["template"]["spec"]
            self.assertEqual(pod["serviceAccountName"], name)
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertFalse(app["ServiceAccount", name]["automountServiceAccountToken"])
            volumes = {v["name"]: v for v in pod["volumes"]}
            self.assertEqual({v["secret"]["secretName"] for v in volumes.values() if "secret" in v},
                             {s + "-secret" for s in secrets})
            for secret in secrets:
                self.assertEqual(sources[secret + "-secret"], {secret})
            self.assertEqual([v["persistentVolumeClaim"]["claimName"] for v in volumes.values()
                              if "persistentVolumeClaim" in v], [claim])
            for container in pod["containers"]:
                self.assertNotIn("envFrom", container)
                for var in container.get("env", []):
                    self.assertTrue(var.get("value", "").startswith("/") or
                                    var == {"name": "WAKE_ENABLED", "value": "false"})
                if container["name"] == "edge":
                    self.assertFalse(any("persistentVolumeClaim" in volumes[m["name"]] or
                                         volumes[m["name"]].get("secret", {}).get("secretName")
                                         == "feedback-relay-secret" for m in container["volumeMounts"]))

    def test_publisher_boundary(self):
        app = resources(STAGE / "app")
        deny = app["NetworkPolicy", "feedback-default-deny"]["spec"]
        self.assertEqual(deny["podSelector"], {})
        self.assertCountEqual(deny["policyTypes"], ["Ingress", "Egress"])
        self.assertFalse(deny.get("ingress") or deny.get("egress"))
        policy = app["CiliumNetworkPolicy", "feedback-publisher"]["spec"]
        self.assertFalse(policy["ingress"])
        dns, *destinations = policy["egress"]
        self.assertEqual(dns["toEndpoints"][0]["matchLabels"]["k8s:k8s-app"], "kube-dns")
        self.assertCountEqual(peers(destinations, "toEndpoints"), [
            ("feedback-updates", "feedback-relay", "9443"),
            ("network", "feedback-origin", "8443"),
        ])
        spec = app["CronJob", "feedback-publisher"]["spec"]
        self.assertEqual(spec["concurrencyPolicy"], "Forbid")
        template = spec["jobTemplate"]["spec"]["template"]
        self.assertTrue(policy["endpointSelector"]["matchLabels"].items() <= template["metadata"]["labels"].items())
        self.assertEqual(template["spec"]["containers"][0]["command"], ["node", "publisher/main.ts"])

    def test_relay_boundary(self):
        app = resources(STAGE / "app")
        policy = app["CiliumNetworkPolicy", "feedback-relay"]["spec"]
        labels = app["Deployment", "feedback-relay"]["spec"]["template"]["metadata"]["labels"]
        self.assertTrue(policy["endpointSelector"]["matchLabels"].items() <= labels.items())
        dns, provider = policy["egress"]
        self.assertEqual(dns["toEndpoints"][0]["matchLabels"]["k8s:k8s-app"], "kube-dns")
        self.assertEqual(dns["toPorts"][0]["rules"]["dns"], [{"matchName": "api.push.apple.com"}])
        self.assertEqual(provider, {"toFQDNs": [{"matchName": "api.push.apple.com"}],
                                    "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}]}]})
        callers = peers(policy["ingress"], "fromEndpoints")
        self.assertCountEqual(callers, [("network", "feedback-passthrough", "8443"),
                                        ("feedback-updates", "feedback-publisher", "9443"),
                                        ("observability", "feedback-collector", "10443")])
        for (kind, _), obj in app.items():
            if kind == "Service":
                self.assertEqual(obj["spec"].get("type", "ClusterIP"), "ClusterIP")
                self.assertNotIn(8080, [p["targetPort"] for p in obj["spec"]["ports"]])


if __name__ == "__main__":
    unittest.main()
