"""Public status-page maintenance notice client."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .state import MaintenanceError

STATUS_PAGE_SLUG = os.environ.get("STATUS_PAGE_SLUG", "thezoo")


class StatusApi:
    def __init__(self):
        self.base_url = os.environ.get("STATUS_API_URL", "https://status.thezoo.house").rstrip("/")
        self.api_key = os.environ.get("STATUS_API_KEY")
        if not self.api_key:
            raise MaintenanceError(
                "STATUS_API_KEY is required when --public-status is requested"
            )

    def request(self, path, method="GET", payload=None):
        body = None
        headers = {
            "Accept": "application/json",
            "User-Agent": "home-k8s-cluster-maintenance/1.0",
            "X-API-Key": self.api_key,
        }
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response_body = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            raise MaintenanceError(
                f"status API {method} {path} returned HTTP {exc.code}: {detail[:500]}"
            ) from exc
        except urllib.error.URLError as exc:
            raise MaintenanceError(f"status API {method} {path} failed: {exc.reason}") from exc
        if not response_body:
            return None
        try:
            return json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise MaintenanceError(f"status API {method} {path} returned non-JSON data") from exc

    def page_id(self):
        pages = self.request("/api/pages")
        if not isinstance(pages, list) or any(not isinstance(page, dict) for page in pages):
            raise MaintenanceError("status API /api/pages returned unexpected payload")
        page = next((page for page in pages if page.get("slug") == STATUS_PAGE_SLUG), None)
        if not page:
            raise MaintenanceError(f"status page {STATUS_PAGE_SLUG!r} does not exist")
        page_id = page.get("id")
        if not isinstance(page_id, str) or not page_id:
            raise MaintenanceError(f"status page {STATUS_PAGE_SLUG!r} did not include a valid ID")
        return page_id

    def begin_notice(self, reason):
        page_id = urllib.parse.quote(self.page_id(), safe="")
        notice = self.request(
            f"/api/pages/{page_id}/notices",
            method="POST",
            payload={
                "title": f"Scheduled maintenance: {reason}",
                "initial_update": "Scheduled maintenance is now in progress.",
                "status": "identified",
                "severity": "warning",
            },
        )
        notice_id = notice.get("id") if isinstance(notice, dict) else None
        if not isinstance(notice_id, str) or not notice_id:
            raise MaintenanceError("status API did not return a maintenance notice ID")
        return notice_id

    def resolve_notice(self, notice_id):
        page_id = urllib.parse.quote(self.page_id(), safe="")
        self.request(
            f"/api/pages/{page_id}/notices/{urllib.parse.quote(notice_id, safe='')}/resolve",
            method="PUT",
            payload={"message": "Scheduled maintenance is complete."},
        )
