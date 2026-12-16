"""Forward selected SMS alerts as fixed summaries, never the handset's raw text."""
import hmac
import json
import os
import smtplib
import ssl
import sys
from dataclasses import dataclass
from email.headerregistry import Address
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer

MAX_REQUEST = 16384
PATH = "/v1/sms-alert"


@dataclass(frozen=True)
class Rule:
    contains_all: tuple[str, ...]
    summary: str


def load_rules(value):
    rules = json.loads(value)
    if not isinstance(rules, list) or not rules:
        raise ValueError("Configure at least one alert rule")
    output = []
    for rule in rules:
        needles, summary = rule["contains_all"], rule["summary"]
        if (not isinstance(needles, list) or len(needles) < 2
                or any(not isinstance(s, str) or not s.strip() for s in needles)
                or not isinstance(summary, str) or not 0 < len(summary.strip()) <= 300):
            raise ValueError("Each rule needs at least two nonempty literals and a fixed summary")
        output.append(Rule(tuple(s.casefold() for s in needles), summary))
    return output


def select_alert(title, message, expected_title, rules):
    # The app appends a localized suffix when it detects a verification code.
    # Exact title also rejects tests, calls, and other Carbon Copy event types.
    if title != expected_title:
        return None
    folded = message.casefold()
    return next((r.summary for r in rules if all(s in folded for s in r.contains_all)), None)


class RelayHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, *_):
        # Never log the URL, request body, headers, or a provider exception.
        pass

    def respond(self, status):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.respond(204 if self.path == "/healthz" else 404)

    def do_POST(self):
        if self.path != PATH:
            return self.respond(404)
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not hmac.compare_digest(
            headers[0].encode(), self.server.authorization
        ):
            return self.respond(401)
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            return self.respond(415)
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                raise ValueError
            size = int(lengths[0])
            if not 0 < size <= MAX_REQUEST:
                return self.respond(413)
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError
            event = json.loads(data.decode("utf-8"))
            if (not isinstance(event, dict) or set(event) != {"title", "message"}
                    or not all(isinstance(v, str) for v in event.values())):
                raise ValueError
        except (ValueError, OSError):
            return self.respond(400)
        summary = select_alert(event["title"], event["message"], self.server.sms_title, self.server.rules)
        if summary is not None:
            try:
                self.server.deliver(summary)
            except (smtplib.SMTPException, OSError):
                print("SMS alert mail delivery failed", file=sys.stderr)
                return self.respond(503)
        return self.respond(204)


def smtp_sender(env):
    host = env["SMTP_HOST"]
    port = int(env.get("SMTP_PORT", "465"))
    sender = Address(addr_spec=env["SMTP_FROM"])
    recipient = Address(addr_spec=env["SMTP_TO"])
    username, password = env["SMTP_USER"], env["SMTP_PASSWORD"]
    if not (host and username and password and sender.domain and recipient.domain):
        raise ValueError("SMTP host, credentials, and valid addresses are required")
    tls = ssl.create_default_context()

    def deliver(summary):
        email = EmailMessage()
        email["From"], email["To"] = sender, recipient
        email["Subject"] = "[SMS alert]"
        email.set_content(summary)
        with smtplib.SMTP_SSL(host, port, context=tls, timeout=8) as smtp:
            smtp.login(username, password)
            smtp.send_message(email, from_addr=sender.addr_spec, to_addrs=[recipient.addr_spec])
    return deliver


def main():
    token = os.environ["RELAY_TOKEN"]
    if len(token) < 32 or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise ValueError("Use a random token of at least 32 ASCII characters")
    title = os.environ.get("SMS_TITLE", "Receive SMS").strip()
    if not title:
        raise ValueError("SMS title cannot be empty")
    rules = load_rules(os.environ["SMS_RULES"])
    deliver = smtp_sender(os.environ)
    with HTTPServer((os.environ.get("LISTEN_HOST", "127.0.0.1"), 8080), RelayHandler) as server:
        server.authorization = ("Bearer " + token).encode()
        server.sms_title, server.rules, server.deliver = title, rules, deliver
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError):
        raise SystemExit("Invalid relay configuration. See README.") from None
