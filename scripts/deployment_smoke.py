"""Real HTTPS checks against localhost synthetic deployment; never prints credentials."""
import argparse
import http.cookiejar
import json
import re
import ssl
import time
import uuid
from html.parser import HTMLParser
from pathlib import Path
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener


class Fields(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = {}
        self.options = {}
        self.select = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and "name" in attrs:
            self.inputs[attrs["name"]] = attrs.get("value", "")
        if tag == "select":
            self.select = attrs.get("name")
        if tag == "option" and self.select and attrs.get("value"):
            self.options.setdefault(self.select, []).append(attrs["value"])

    def handle_endtag(self, tag):
        if tag == "select":
            self.select = None


class Browser:
    def __init__(self, context, base_url="https://localhost"):
        if base_url not in {"https://localhost", "https://127.0.0.1", "https://127.0.0.1:8443"}:
            raise ValueError("Only local acceptance endpoints are allowed")
        self.base_url = base_url
        self.cookies = http.cookiejar.CookieJar()
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), HTTPCookieProcessor(self.cookies))

    def request(self, path, data=None, as_json=False):
        headers = {"Referer": self.base_url + "/"}
        if data is not None:
            headers["X-CSRFToken"] = next(c.value for c in self.cookies if c.name == "csrftoken")
            headers["Content-Type"] = "application/json" if as_json else "application/x-www-form-urlencoded"
            data = json.dumps(data).encode() if as_json else urlencode(data).encode()
        request = Request(self.base_url + path, data=data, headers=headers)
        try:
            response = self.opener.open(request, timeout=240)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read().decode(), dict(response.headers)

    def login(self, username, password):
        self.request("/accounts/login/")
        status, page, _ = self.request("/accounts/login/", {"username": username, "password": password})
        assert status == 200 and 'name="password"' not in page, "Login failed"
        assert any(c.name == "sessionid" and c.secure for c in self.cookies), "Secure session cookie missing"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--accounts", required=True)
    parser.add_argument("--ca", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--verify-only", action="store_true", help="After restore: health, static, logins and existing records only")
    args = parser.parse_args()
    passwords = {}
    for line in Path(args.accounts).read_text(encoding="utf-8-sig").splitlines():
        if ": " in line:
            name, password = line.split(": ", 1)
            passwords[name] = password
    context = ssl.create_default_context(cafile=args.ca)
    report = {"synthetic": True, "release_allowed": False, "checks": [],
              "observed_at": datetime.now(timezone.utc).isoformat(), "verify_only": args.verify_only}

    def checked(name):
        report["checks"].append(name)
        print(name + ": OK")

    try:
        buyer = Browser(context)
        status, body, headers = buyer.request("/health/ready/")
        assert status == 200 and json.loads(body)["status"] == "ok"
        assert "Strict-Transport-Security" in headers
        for asset, mime in (("demo.css", "text/css"), ("demo.js", "javascript"), ("widget.js", "javascript")):
            asset_status, _, asset_headers = buyer.request("/static/chat/" + asset)
            assert asset_status == 200 and mime in asset_headers.get("Content-Type", ""), "Invalid static asset MIME type"
        checked("HTTPS, readiness, static")
        if args.verify_only:
            manager, realtor = Browser(context), Browser(context)
            manager.login("demo_manager", passwords["demo_manager"])
            assert "Синтетический покупатель" in manager.request("/api/leads/crm/")[1]
            realtor.login("demo_realtor_1", passwords["demo_realtor_1"])
            clients = json.loads(realtor.request("/realtor/api/clients/")[1])["clients"]
            assert clients
            page = realtor.request(f"/realtor/clients/{clients[0]['id']}/")[1]
            assert "cancelled" in page
            checked("Restored CRM lead, realtor registration, cancelled booking and account access")
            return
        buyer.request("/demo/")
        status, body, _ = buyer.request("/api/chat/start/", {}, True)
        assert status == 200
        conversation = json.loads(body)["conversation_id"]
        path = f"/api/chat/{conversation}/messages/"
        payload = {"request_id": str(uuid.uuid4()), "content": "Ищу двухкомнатную квартиру до 8 миллионов"}
        status, body, _ = buyer.request(path, payload, True)
        assert status == 200
        result = json.loads(body)
        assert json.loads(buyer.request(path, payload, True)[1]) == json.loads(body), "Message replay differs"
        assert Browser(context).request(path)[0] == 404
        report["model_cards_present"] = bool(result["messages"][-1].get("metadata", {}).get("cards"))
        form = result["contact_form"]["url"]
        buyer.request(form)
        _, page, _ = buyer.request(form, {"action": "preview", "name": "Синтетический покупатель", "phone": "79990000081", "inquiry_type": "consultation"})
        token = Fields(page).inputs["token"]
        buyer.request(form, {"action": "submit", "token": token})
        assert json.loads(buyer.request(path)[1]).get("lead_id") is None
        for _ in range(2):
            buyer.request(form, {"action": "submit", "token": token, "consent": "yes"})
        snapshot = json.loads(buyer.request(path)[1])
        assert snapshot.get("lead_id")
        checked("Buyer handoff, explicit consent, replay, visitor isolation")
        manager = Browser(context)
        manager.login("demo_manager", passwords["demo_manager"])
        crm = f"/api/leads/crm/{snapshot['lead_id']}/"
        assert manager.request(crm)[0] == 200
        checked("Manager CRM access")

        first, second = Browser(context), Browser(context)
        first.login("demo_realtor_1", passwords["demo_realtor_1"])
        second.login("demo_realtor_2", passwords["demo_realtor_2"])
        page = first.request("/realtor/")[1]
        developer = Fields(first.request("/realtor/clients/new/")[1]).options["developer"][0]
        data = {"developer": developer, "name": "Синтетический клиент", "phone": "79990000082", "confirmed": "on"}
        status, body, _ = first.request("/realtor/api/clients/", data)
        assert status == 201
        registration = json.loads(body)
        assert json.loads(first.request("/realtor/api/clients/", data)[1]) == registration
        assert second.request("/realtor/api/clients/", data)[0] == 409
        assert second.request(f"/realtor/clients/{registration['id']}/")[0] == 404
        assert first.request("/api/leads/crm/")[0] == 403
        match = re.search(r'href="(/realtor/materials/\d+/download/)"', page)
        assert match and first.request(match[1])[0] == 200
        checked("Realtor roles, materials, registration replay/conflict")
        client_path = f"/realtor/clients/{registration['id']}/"
        fields = Fields(first.request(client_path)[1])
        apartment = fields.options["apartment"][0]
        booking = {"apartment": apartment, "operation_key": fields.inputs["operation_key"], "confirmed": "on"}
        for _ in range(2):
            assert first.request(client_path + "book/", booking)[0] == 200
        data["phone"] = "79990000083"
        other = json.loads(second.request("/realtor/api/clients/", data)[1])
        assert second.request(f"/realtor/clients/{other['id']}/book/", {**booking, "operation_key": str(uuid.uuid4())})[0] == 409
        page = first.request(client_path)[1]
        cancel = re.search(r'action="(/realtor/bookings/\d+/cancel/)"', page)[1]
        assert first.request(cancel, {"confirmed": "on"})[0] == 200
        checked("Booking replay, apartment conflict, cancellation")
        # Give real beat/worker one sweep; no provider or CRM payload is printed.
        for _ in range(15):
            page = buyer.request(form)[1]
            if "delivered" in page:
                break
            time.sleep(1)
        report["crm_delivery_visible"] = "delivered" in page
        assert report["crm_delivery_visible"], "Real worker delivery not observed"
        checked("Real beat and worker CRM delivery")
    finally:
        Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
